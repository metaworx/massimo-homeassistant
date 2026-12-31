"""Heating units: Home Assistant entities described as a unit of Massimo's.

Massimo takes a unit from its source as a description, its fields and
actions with their types, options, bounds and labels, and then the fields'
values (Massimo's docs/api-v1.md, "Units"). It knows no vocabulary of Home
Assistant's: this module turns the entities the owner picked into such a
description, an entity's state into a field's value, and a value Massimo
sends back into the entity's service call.

A unit is a subentry of the Massimo entry. Its data:

    {"kind": "heat_source",
     "entities": [{"entity": "<registry id>", "role": "mode", "writable": true}]}

A field's key is the entity's registry id, which stays when the entity is
renamed; its group is the entity's device. A unit's own key at Massimo, the
source key, is its subentry's id.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service as service_helper
from homeassistant.helpers import translation

from .const import LOGGER

# The subentry's type and the members of its data.
SUBENTRY_UNIT: Final = "unit"
CONF_KIND: Final = "kind"
CONF_ENTITIES: Final = "entities"
CONF_ENTITY: Final = "entity"
CONF_ROLE: Final = "role"
CONF_WRITABLE: Final = "writable"

# The one kind Massimo's page knows.
KIND: Final = "heat_source"

# The languages Massimo keeps a label in; any other is dropped there.
LANGUAGES: Final = ("de", "en", "fr", "it", "nl", "pl")

# Massimo's bounds of a description (its internal/units/units.go).
MAX_BODY: Final = 64 << 10
MAX_FIELDS: Final = 200
MAX_OPTIONS: Final = 50
MAX_ACTIONS: Final = 20
MAX_PARAMS: Final = 10
MAX_TEXT: Final = 256
MAX_UNITS: Final = 32

ENUM: Final = "enum"
NUMBER: Final = "number"
BOOL: Final = "bool"
TEXT: Final = "text"
DATE: Final = "date"

# The roles a field may have, each at most once in a unit, and the types
# the form offers each to. Massimo ties no role to a type; these keep a
# temperature from being a text.
ROLES: Final[dict[str, frozenset[str]]] = {
    "mode": frozenset({ENUM}),
    "activity": frozenset({ENUM, TEXT}),
    "state": frozenset({ENUM, TEXT}),
    "fault": frozenset({BOOL}),
    "fault_text": frozenset({TEXT, ENUM}),
    "connection": frozenset({ENUM, TEXT, BOOL}),
    "outside_temp": frozenset({NUMBER}),
    "room_temp": frozenset({NUMBER}),
    "room_target": frozenset({NUMBER}),
    "dhw_temp": frozenset({NUMBER}),
}

# The domains whose entities are a field, and of those the ones Massimo's
# users may set, by the service that sets them.
READ_DOMAINS: Final = frozenset({"sensor", "binary_sensor"})
WRITE_DOMAINS: Final = frozenset(
    {"select", "input_select", "switch", "input_boolean", "number", "input_number", "date", "text", "input_text"}
)
# The domains whose entities are several fields, each a part of the
# entity keyed "<registry id>:<part>": a thermostat's mode, its target and
# what it measures.
PART_DOMAINS: Final = frozenset({"climate", "water_heater"})
CONF_PARTS: Final = "parts"
HVAC_ACTIONS: Final = ("off", "preheating", "heating", "cooling", "drying", "fan", "idle", "defrosting")
# A part's name where Home Assistant has none to translate.
PART_NAMES: Final = {
    "hvac_mode": "Mode",
    "preset_mode": "Preset",
    "temperature": "Target temperature",
    "current_temperature": "Current temperature",
    "hvac_action": "Current action",
    "operation_mode": "Operation mode",
}
FIELD_DOMAINS: Final = READ_DOMAINS | WRITE_DOMAINS | PART_DOMAINS
# The domains whose entities are an action without parameters, and every
# domain the owner may pick an entity of.
BUTTON_DOMAINS: Final = frozenset({"button", "input_button"})
ENTITY_DOMAINS: Final = FIELD_DOMAINS | BUTTON_DOMAINS

# An action of the owner's making, in a unit's data: a service or a
# script, its target and fixed data, and the fields of the service that
# the person in Massimo fills in.
CONF_ACTIONS: Final = "actions"
CONF_KEY: Final = "key"
CONF_NAME: Final = "name"
CONF_CONFIRM: Final = "confirm"
CONF_SERVICE: Final = "service"
CONF_TARGET: Final = "target"
CONF_DATA: Final = "data"
CONF_PARAMS: Final = "params"
MAX_PARAMS: Final = 10
MAX_KEY: Final = 128
_KEY: Final = re.compile(r"[a-z0-9_.:-]+")

# Why a description is not sent (check).
TOO_MANY_FIELDS: Final = "fields"
TOO_MANY_ACTIONS: Final = "actions"
TOO_LARGE: Final = "size"
EMPTY: Final = "empty"


def source_key(subentry_id: str) -> str:
    """A unit's key at Massimo: its subentry's id in lower case, which
    Massimo's keys are."""
    return subentry_id.lower()


def description_language(language: str) -> str:
    """The language a description names as its own: the primary subtag of
    Home Assistant's where Massimo keeps labels in it, else en, under which
    the names then go, so that Massimo never drops them all."""
    primary = language.split("-")[0].lower()
    return primary if primary in LANGUAGES else "en"


def _refused(char: str) -> bool:
    """Whether Massimo refuses a character in a label, a unit of measure
    or an option's value: a control or a format character, but the
    zero-width joiner."""
    return char != "\u200d" and unicodedata.category(char) in ("Cc", "Cf")


def cut(text: str, size: int = MAX_TEXT) -> str:
    """A text of at most that many bytes, cut between characters."""
    return text.encode()[:size].decode(errors="ignore")


def clean(text: str) -> str:
    """A text as a label may be: the characters Massimo refuses as spaces,
    and no longer than a label."""
    return cut("".join(" " if _refused(char) else char for char in text).strip())


def valid_key(key: str) -> bool:
    """Whether Massimo takes a text as a key."""
    return bool(_KEY.fullmatch(key)) and len(key) <= MAX_KEY and key not in (".", "..")


def make_key(text: str, taken: set[str] | frozenset[str] = frozenset()) -> str:
    """A key Massimo takes, made from a name, and none of those taken."""
    base = re.sub(r"[^a-z0-9_.:-]+", "_", text.lower()).strip("_.")[: MAX_KEY - 4] or "x"
    key, count = base, 1
    while key in taken:
        count += 1
        key = f"{base}_{count}"
    return key


def _plain_option(option: str) -> bool:
    """Whether Massimo takes a text as an option's value."""
    return bool(option) and len(option.encode()) <= MAX_TEXT and not any(_refused(char) for char in option)


def _number(value: Any) -> float | None:
    """A finite number, or None."""
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True, slots=True)
class Call:
    """A service call that carries a command out."""

    domain: str
    service: str
    data: dict[str, Any]
    entity_id: str | None = None


@dataclass(slots=True)
class Part:
    """One field of a unit: the entity it reads, the field as the
    description has it, and how its value is read and set."""

    key: str
    entity_id: str
    field: dict[str, Any]
    read: Callable[[State], Any] = lambda state: None
    write: Callable[[Any], Call] | None = None
    # The call the entity takes, also where the owner left the field
    # read-only: kept for a unit built from this one.
    kept_write: Callable[[Any], Call] | None = None

    def value(self, state: State | None) -> Any:
        """The field's value in a state, or None where the state gives
        none: an entity that is gone, unknown or unavailable, or a state
        its field does not allow. Massimo keeps the value it had."""
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return self.read(state)


@dataclass(slots=True)
class Action:
    """One action of a unit: the action as the description has it, and the
    call that runs it with the parameters Massimo sends."""

    key: str
    action: dict[str, Any]
    call: Callable[[dict[str, Any]], Call]
    entity_id: str | None = None


@dataclass(slots=True)
class Unit:
    """A unit as it is sent: its source key, its description, and its
    parts by their keys. ``notes`` says what of the owner's choice is not
    in it, and ``problem`` why Massimo would refuse it."""

    key: str
    title: str
    description: dict[str, Any]
    parts: dict[str, Part] = field(default_factory=dict)
    actions: dict[str, Action] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    problem: str | None = None

    @property
    def entity_ids(self) -> set[str]:
        """The entities whose states the unit follows."""
        return {part.entity_id for part in self.parts.values()} | {
            action.entity_id for action in self.actions.values() if action.entity_id
        }

    @callback
    def values(self, hass: HomeAssistant) -> dict[str, Any]:
        """Every field's value now, those without one left out."""
        out = {}
        for key, part in self.parts.items():
            value = part.value(hass.states.get(part.entity_id))
            if value is not None:
                out[key] = value
        return out

    @callback
    def available(self, hass: HomeAssistant) -> bool:
        """Whether any entity of the unit can be reached."""
        return any(
            (state := hass.states.get(entity_id)) is not None and state.state != STATE_UNAVAILABLE
            for entity_id in self.entity_ids
        )


def size(description: dict[str, Any]) -> int:
    """The bytes a description is sent as."""
    return len(json.dumps(description, ensure_ascii=False, separators=(",", ":")).encode())


def check(description: dict[str, Any]) -> str | None:
    """Why Massimo would refuse a description for its size, or None."""
    if not description.get("fields") and not description.get("actions"):
        return EMPTY
    if len(description.get("fields") or []) > MAX_FIELDS:
        return TOO_MANY_FIELDS
    if len(description.get("actions") or []) > MAX_ACTIONS:
        return TOO_MANY_ACTIONS
    if size(description) > MAX_BODY:
        return TOO_LARGE
    return None


def _attribute(entry: er.RegistryEntry, state: State | None, name: str) -> Any:
    """An entity's attribute, from its state or, without one, from what
    the registry keeps of it."""
    if state is not None and name in state.attributes:
        return state.attributes[name]
    return (entry.capabilities or {}).get(name)


def _device_class(entry: er.RegistryEntry, state: State | None) -> str | None:
    return entry.device_class or entry.original_device_class or (state and state.attributes.get("device_class"))


def _unit_of_measure(entry: er.RegistryEntry, state: State | None) -> str | None:
    unit = (state and state.attributes.get("unit_of_measurement")) or entry.unit_of_measurement
    return clean(str(unit)) or None if unit else None


def entity_name(entry: er.RegistryEntry, state: State | None) -> str:
    """An entity's name as Home Assistant shows it: the owner's, else the
    integration's, else the state's, else its id."""
    return entry.name or entry.original_name or (state.name if state else None) or entry.entity_id


def _names(
    entry: er.RegistryEntry, state: State | None, lang: str, translations: Mapping[str, Mapping[str, str]]
) -> dict[str, str]:
    """An entity's labels by language: its name under the description's
    own, and, where the name is the integration's translated one, that of
    each other language Home Assistant has; a name with a placeholder is
    left to the registry's."""
    labels = {lang: clean(entity_name(entry, state))}
    if entry.name or not entry.translation_key or not entry.has_entity_name:
        return labels
    key = f"component.{entry.platform}.entity.{entry.domain}.{entry.translation_key}.name"
    for language, texts in translations.items():
        name = texts.get(key)
        if language != lang and name and "{" not in name:
            labels[language] = clean(name)
    return labels


def _option_labels(
    entry: er.RegistryEntry, state: State | None, option: str, translations: Mapping[str, Mapping[str, str]]
) -> dict[str, str]:
    """An option's labels, in each language Home Assistant translates the
    state in: the entity's own translation, else its device class's."""
    keys = []
    if entry.translation_key:
        keys.append(f"component.{entry.platform}.entity.{entry.domain}.{entry.translation_key}.state.{option}")
    keys.append(f"component.{entry.domain}.entity_component.{_device_class(entry, state) or '_'}.state.{option}")
    labels = {}
    for language, texts in translations.items():
        name = next((texts[key] for key in keys if texts.get(key)), None)
        if name and "{" not in name:
            labels[language] = clean(name)
    return labels


def _options(entry: er.RegistryEntry, state: State | None) -> list[str] | None:
    """An enum entity's options where Massimo takes them all, else None:
    at most 50, each a plain text of 1 to 256 bytes, none twice."""
    options = _attribute(entry, state, "options")
    if not isinstance(options, list | tuple) or not options or len(options) > MAX_OPTIONS:
        return None
    options = [str(option) for option in options]
    if len(set(options)) != len(options) or not all(_plain_option(option) for option in options):
        return None
    return options


def _bounds(entry: er.RegistryEntry, state: State | None) -> dict[str, float]:
    """A number entity's min, max and step. The step is given only where
    min is a whole number of steps: Massimo counts steps from min, Home
    Assistant does not, and a step that does not fit would refuse values
    the entity takes."""
    out = {}
    low, high = _number(_attribute(entry, state, "min")), _number(_attribute(entry, state, "max"))
    if low is not None and high is not None and low > high:
        low = high = None
    if low is not None:
        out["min"] = low
    if high is not None:
        out["max"] = high
    step = _number(_attribute(entry, state, "step"))
    if step is not None and step > 0:
        steps = (low or 0) / step
        if abs(steps - round(steps)) < 1e-6:
            out["step"] = step
    return out


def _read_enum(options: list[str]) -> Callable[[State], Any]:
    return lambda state: state.state if state.state in options else None


def _read_bool(state: State) -> Any:
    return {STATE_ON: True, STATE_OFF: False}.get(state.state)


def _read_date(state: State) -> Any:
    try:
        return date.fromisoformat(state.state[:10]).isoformat()
    except ValueError:
        return None


def _read_text(state: State) -> Any:
    return cut("".join(" " if unicodedata.category(char) == "Cc" else char for char in state.state))


def _part(
    entry: er.RegistryEntry,
    state: State | None,
    lang: str,
    translations: Mapping[str, Mapping[str, str]],
) -> Part | None:
    """An entity as a field, or None for a domain that is none."""
    domain, entity_id = entry.domain, entry.entity_id
    if domain not in FIELD_DOMAINS:
        return None
    described: dict[str, Any] = {"key": entry.id, "labels": _names(entry, state, lang, translations)}
    part = Part(entry.id, entity_id, described)
    device_class = _device_class(entry, state)
    enum = domain in ("select", "input_select") or (domain == "sensor" and device_class == "enum")
    options = _options(entry, state) if enum else None

    if options:
        described["type"] = ENUM
        described["options"] = [
            {"value": option, "labels": labels}
            if (labels := _option_labels(entry, state, option, translations))
            else {"value": option}
            for option in options
        ]
        part.read = _read_enum(options)
        if domain != "sensor":
            part.write = lambda value: Call(domain, "select_option", {"option": value}, entity_id)
    elif enum:
        # More options than Massimo takes, or one it refuses: a text to
        # read, since a text has no options to choose from.
        described["type"] = TEXT
        part.read = _read_text
    elif domain in ("binary_sensor", "switch", "input_boolean"):
        described["type"] = BOOL
        part.read = _read_bool
        if domain != "binary_sensor":
            part.write = lambda value: Call(domain, "turn_on" if value else "turn_off", {}, entity_id)
    elif domain in ("number", "input_number"):
        described["type"] = NUMBER
        described |= _bounds(entry, state)
        part.read = lambda state: _number(state.state)
        part.write = lambda value: Call(domain, "set_value", {"value": value}, entity_id)
    elif domain == "date" or (domain == "sensor" and device_class == "date"):
        described["type"] = DATE
        part.read = _read_date
        if domain == "date":
            part.write = lambda value: Call(domain, "set_value", {"date": value}, entity_id)
    elif domain in ("text", "input_text"):
        described["type"] = TEXT
        part.read = _read_text
        part.write = lambda value: Call(domain, "set_value", {"value": value}, entity_id)
    elif _unit_of_measure(entry, state) or _attribute(entry, state, "state_class"):
        described["type"] = NUMBER
        part.read = lambda state: _number(state.state)
    else:
        described["type"] = TEXT
        part.read = _read_text
    if described["type"] == NUMBER and (unit := _unit_of_measure(entry, state)):
        described["unit"] = unit
    return part


def _part_names(
    entry: er.RegistryEntry, state: State | None, name: str, lang: str, translations: Mapping[str, Mapping[str, str]]
) -> dict[str, str]:
    """The labels of an entity's part: the entity's name and the part's,
    which Home Assistant translates as the attribute's name."""
    own = entity_name(entry, state)
    labels = {lang: clean(f"{own} {PART_NAMES[name]}")}
    key = f"component.{entry.domain}.entity_component._.state_attributes.{name}.name"
    for language, texts in translations.items():
        if texts.get(key):
            labels[language] = clean(f"{own} {texts[key]}")
    return labels


def _part_options(
    entry: er.RegistryEntry, name: str | None, options: list[str], translations: Mapping[str, Mapping[str, str]]
) -> list[dict[str, Any]]:
    """An enum part's options with their labels: the entity's own
    translation of each, else its domain's; ``name`` is the attribute the
    options are of, None for the state."""
    of = f"state_attributes.{name}.state" if name else "state"
    keys = [f"component.{entry.domain}.entity_component._.{of}."]
    if entry.translation_key:
        keys.insert(0, f"component.{entry.platform}.entity.{entry.domain}.{entry.translation_key}.{of}.")
    out = []
    for option in options:
        labels = {}
        for language, texts in translations.items():
            text = next((texts[key + option] for key in keys if texts.get(key + option)), None)
            if text and "{" not in text:
                labels[language] = clean(text)
        out.append({"value": option} | ({"labels": labels} if labels else {}))
    return out


def _plain_options(options: Any) -> list[str] | None:
    """A list of options where Massimo takes them all, else None."""
    if not isinstance(options, list | tuple) or not options or len(options) > MAX_OPTIONS:
        return None
    options = [str(option) for option in options]
    if len(set(options)) != len(options) or not all(_plain_option(option) for option in options):
        return None
    return options


def _thermostat(
    hass: HomeAssistant,
    entry: er.RegistryEntry,
    state: State | None,
    lang: str,
    translations: Mapping[str, Mapping[str, str]],
    known: frozenset[str] | set[str],
) -> list[Part]:
    """A climate or water heater entity as its parts: only those the
    entity supports. ``known`` are the parts it had when built before:
    what a thermostat does now is in its state only while it does
    something, and the field stays once it was seen."""
    domain, entity_id = entry.domain, entry.entity_id
    features = int(_attribute(entry, state, "supported_features") or entry.supported_features or 0)
    attributes = state.attributes if state is not None else {}
    parts: list[Part] = []

    def add(name: str, kind: str, read: Callable[[State], Any], **described: Any) -> Part:
        labels = _part_names(entry, state, name, lang, translations)
        part = Part(f"{entry.id}:{name}", entity_id, {"key": f"{entry.id}:{name}", "labels": labels, "type": kind})
        part.field |= described
        part.read = read
        parts.append(part)
        return part

    def enum(name: str, options: list[str], attribute: str | None, service: str | None) -> None:
        part = add(
            name,
            ENUM,
            (lambda state: _among(state.attributes.get(attribute), options))
            if attribute
            else (lambda state: _among(state.state, options)),
            options=_part_options(entry, attribute, options, translations),
        )
        if service:
            part.write = lambda value: Call(domain, service, {name: value}, entity_id)

    # The mode: a thermostat's is its state, as a water heater's operation.
    mode, modes = ("hvac_mode", "hvac_modes") if domain == "climate" else ("operation_mode", "operation_list")
    settable = domain == "climate" or features & 2
    if options := _plain_options(_attribute(entry, state, modes)):
        enum(mode, options, None, f"set_{mode}" if settable else None)
    if domain == "climate" and features & 16 and (options := _plain_options(_attribute(entry, state, "preset_modes"))):
        enum("preset_mode", options, "preset_mode", "set_preset_mode")
    unit = clean(str(hass.config.units.temperature_unit))
    if features & 1:
        bounds = {}
        low, high = _number(_attribute(entry, state, "min_temp")), _number(_attribute(entry, state, "max_temp"))
        if low is not None and high is not None and low <= high:
            bounds = {"min": low, "max": high}
            step = _number(_attribute(entry, state, "target_temp_step"))
            if step and step > 0 and abs(low / step - round(low / step)) < 1e-6:
                bounds["step"] = step
        target = add(
            "temperature", NUMBER, lambda state: _number(state.attributes.get("temperature")), unit=unit, **bounds
        )
        target.write = lambda value: Call(domain, "set_temperature", {"temperature": value}, entity_id)
    add("current_temperature", NUMBER, lambda state: _number(state.attributes.get("current_temperature")), unit=unit)
    if domain == "climate" and ("hvac_action" in attributes or f"{entry.id}:hvac_action" in known):
        enum("hvac_action", list(HVAC_ACTIONS), "hvac_action", None)
    return parts


def _among(value: Any, options: list[str]) -> Any:
    return value if value in options else None


def _parts(
    hass: HomeAssistant,
    entry: er.RegistryEntry,
    state: State | None,
    lang: str,
    translations: Mapping[str, Mapping[str, str]],
    known: frozenset[str] | set[str] = frozenset(),
) -> list[Part]:
    """An entity as its fields: one, or a thermostat's several."""
    if entry.domain in PART_DOMAINS:
        return _thermostat(hass, entry, state, lang, translations, known)
    part = _part(entry, state, lang, translations)
    return [part] if part else []


def entity_fields(hass: HomeAssistant, entity: str) -> list[tuple[str, str, str, bool]]:
    """The fields an entity gives, each with its key, its label, its type
    and whether it can be set. For the form, which offers roles by type."""
    entry = er.async_get(hass).entities.get_entry(entity)
    if entry is None:
        return []
    lang = description_language(hass.config.language)
    parts = _parts(hass, entry, hass.states.get(entry.entity_id), lang, {})
    return [(part.key, part.field["labels"][lang], part.field["type"], part.write is not None) for part in parts]


def param(name: str, described: Mapping[str, Any], lang: str = "en") -> dict[str, Any] | None:
    """A service's field as an action's parameter, without its key, or
    None where the person in Massimo cannot fill it in: a number, a select
    of one fixed option, a boolean, a text or a date can be, and a field
    inside a section, or with any other selector, cannot."""
    selector = described.get("selector")
    if not isinstance(selector, Mapping) or len(selector) != 1:
        return None
    ((sort, config),) = selector.items()
    config = config if isinstance(config, Mapping) else {}
    out: dict[str, Any] = {"labels": {lang: clean(str(described.get("name") or name)) or name}}
    if sort == "number":
        out["type"] = NUMBER
        low, high = _number(config.get("min")), _number(config.get("max"))
        if low is not None and high is not None and low > high:
            low = high = None
        if low is not None:
            out["min"] = low
        if high is not None:
            out["max"] = high
        step = _number(config.get("step", 1))
        if step is not None and step > 0 and abs((low or 0) / step - round((low or 0) / step)) < 1e-6:
            out["step"] = step
        if unit := config.get("unit_of_measurement"):
            out["unit"] = clean(str(unit))
    elif sort == "select":
        if config.get("multiple") or config.get("custom_value"):
            return None
        options = []
        for option in config.get("options") or []:
            value = str(option.get("value") if isinstance(option, Mapping) else option)
            label = clean(str(option.get("label") or value)) if isinstance(option, Mapping) else None
            options.append({"value": value} | ({"labels": {lang: label}} if label and label != value else {}))
        values = [option["value"] for option in options]
        if not values or len(values) > MAX_OPTIONS or len(set(values)) != len(values):
            return None
        if not all(_plain_option(value) for value in values):
            return None
        out |= {"type": ENUM, "options": options}
    elif sort == "boolean":
        out["type"] = BOOL
    elif sort == "text":
        if config.get("multiple"):
            return None
        out["type"] = TEXT
    elif sort == "date":
        out["type"] = DATE
    else:
        return None
    return out


def _whole(spec: Mapping[str, Any]) -> bool:
    """Whether a number parameter counts in whole numbers, so that the
    service gets 55 and not 55.0."""
    return spec.get("type") == NUMBER and float(spec.get("step") or 0).is_integer() and "step" in spec


def service_fields(described: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    """A service's fields by name, those inside a section left out."""
    fields = (described or {}).get("fields") or {}
    return {str(name): spec for name, spec in fields.items() if isinstance(spec, Mapping) and "fields" not in spec}


async def async_services(hass: HomeAssistant, names: Any) -> dict[str, dict[str, Any]]:
    """Home Assistant's descriptions of the services named
    (``domain.service``), those it has none of left out."""
    wanted = {str(name) for name in names if name}
    if not wanted:
        return {}
    try:
        described = await service_helper.async_get_all_descriptions(hass)
    except Exception as err:  # noqa: BLE001 - whatever keeps Home Assistant from describing its services
        LOGGER.warning("Home Assistant's services could not be described, so no action has parameters: %r", err)
        described = {}
    out = {}
    for name in wanted:
        domain, _, service = name.partition(".")
        if hass.services.has_service(domain, service):
            out[name] = dict(described.get(domain, {}).get(service) or {})
    return out


def action_services(data: Mapping[str, Any]) -> set[str]:
    """The services a unit's actions call."""
    return {str(conf.get(CONF_SERVICE)) for conf in data.get(CONF_ACTIONS) or [] if conf.get(CONF_SERVICE)}


def _action(
    hass: HomeAssistant,
    conf: Mapping[str, Any],
    lang: str,
    services: Mapping[str, Mapping[str, Any]],
    notes: list[str],
) -> Action | None:
    """An action of the owner's making, or None, with a note, where it
    cannot be run now: its service or its target is gone, or a parameter
    is no longer one."""
    key, name = str(conf.get(CONF_KEY) or ""), str(conf.get(CONF_SERVICE) or "")
    domain, _, service = name.partition(".")
    if not valid_key(key):
        notes.append(f"action {key!r}: no key Massimo takes")
        return None
    if name not in services:
        notes.append(f"action {key}: the service {name} is not there")
        return None
    entity_id = None
    if target := conf.get(CONF_TARGET):
        if (entry := er.async_get(hass).entities.get_entry(target)) is None:
            notes.append(f"action {key}: its target is gone")
            return None
        entity_id = entry.entity_id
    fields = service_fields(services[name])
    params: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    whole: set[str] = set()
    for field_name in list(conf.get(CONF_PARAMS) or [])[:MAX_PARAMS]:
        spec = param(field_name, fields[field_name], lang) if field_name in fields else None
        if spec is None:
            notes.append(f"action {key}: {field_name} cannot be a parameter")
            return None
        param_key = field_name if valid_key(field_name) else make_key(field_name, set(names) | set(fields))
        names[param_key] = field_name
        if _whole(spec):
            whole.add(param_key)
        params.append({"key": param_key} | spec)
    fixed = dict(conf.get(CONF_DATA) or {})

    def call(given: dict[str, Any]) -> Call:
        data = dict(fixed)
        for param_key, value in given.items():
            if param_key in names:
                data[names[param_key]] = int(value) if param_key in whole and float(value).is_integer() else value
        return Call(domain, service, data, entity_id)

    described: dict[str, Any] = {"key": key, "labels": {lang: clean(str(conf.get(CONF_NAME) or key)) or key}}
    if conf.get(CONF_CONFIRM):
        described["confirm"] = True
    if params:
        described["params"] = params
    return Action(key, described, call, entity_id)


async def async_translations(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Home Assistant's texts for a unit's entities, by each language
    Massimo keeps labels in: the entities' names and their states'."""
    registry = er.async_get(hass)
    entries = [
        entry
        for conf in data.get(CONF_ENTITIES) or []
        if (entry := registry.entities.get_entry(conf.get(CONF_ENTITY, ""))) is not None
    ]
    platforms = {entry.platform for entry in entries}
    domains = {entry.domain for entry in entries}
    out: dict[str, dict[str, str]] = {}
    for language in LANGUAGES:
        texts = dict(await translation.async_get_translations(hass, language, "entity", platforms))
        texts |= await translation.async_get_translations(hass, language, "entity_component", domains)
        out[language] = texts
    return out


@callback
def build(
    hass: HomeAssistant,
    key: str,
    title: str,
    data: Mapping[str, Any],
    translations: Mapping[str, Mapping[str, str]] | None = None,
    previous: Unit | None = None,
    services: Mapping[str, Mapping[str, Any]] | None = None,
) -> Unit:
    """A unit from its subentry's title and data, as the entities are now.

    ``services`` are Home Assistant's descriptions of the services the
    unit's actions call (async_services); an action whose service is not
    among them is left out, with a note.

    An entity that is unavailable has lost what it offers, its options and
    its unit of measure: its field stays as ``previous``, the unit built
    before, has it, so that a description does not change, and Massimo
    drop the field's value, each time a device is out of reach.

    A description over Massimo's 64 KiB is built again with the labels of
    its own language alone before it counts as too large.
    """
    unit = _build(hass, key, title, data, translations or {}, previous, services or {})
    if translations and check(unit.description) == TOO_LARGE:
        unit = _build(hass, key, title, data, {}, previous, services or {})
    unit.problem = check(unit.description)
    return unit


def _build(
    hass: HomeAssistant,
    key: str,
    title: str,
    data: Mapping[str, Any],
    translations: Mapping[str, Mapping[str, str]],
    previous: Unit | None,
    services: Mapping[str, Mapping[str, Any]],
) -> Unit:
    entities, devices = er.async_get(hass), dr.async_get(hass)
    lang = description_language(hass.config.language)
    unit = Unit(key, title, {})
    groups: dict[str, dict[str, Any]] = {}
    fields: list[dict[str, Any]] = []
    roles: set[str] = set()
    for conf in data.get(CONF_ENTITIES) or []:
        entry = entities.entities.get_entry(conf.get(CONF_ENTITY, ""))
        if entry is None:
            unit.notes.append(f"{conf.get(CONF_ENTITY)}: the entity is gone")
            continue
        state = hass.states.get(entry.entity_id)
        if entry.domain in BUTTON_DOMAINS:
            # A button is an action without parameters: its press.
            unit.actions[entry.id] = Action(
                entry.id,
                {"key": entry.id, "labels": _names(entry, state, lang, translations)},
                lambda given, domain=entry.domain, entity_id=entry.entity_id: Call(domain, "press", {}, entity_id),
                entry.entity_id,
            )
            continue
        before = (
            [part for key, part in previous.parts.items() if key == entry.id or key.startswith(f"{entry.id}:")]
            if previous
            else []
        )
        if before and (state is None or state.state == STATE_UNAVAILABLE):
            parts = [
                Part(
                    part.key,
                    entry.entity_id,
                    {name: value for name, value in part.field.items() if name not in ("writable", "role", "group")},
                    part.read,
                    part.kept_write,
                )
                for part in before
            ]
        else:
            parts = _parts(hass, entry, state, lang, translations, {part.key for part in before})
        if not parts:
            unit.notes.append(f"{entry.entity_id}: no field can be made of a {entry.domain}")
            continue
        for part in parts:
            # What the owner chose for the field: an entity's own, or that
            # of one of a thermostat's parts.
            name = part.key.partition(":")[2]
            own = (conf.get(CONF_PARTS) or {}).get(name) or {} if name else conf
            described = part.field
            part.kept_write = part.write
            if own.get(CONF_WRITABLE, True) and part.write is not None:
                described["writable"] = True
            else:
                part.write = None
            role = own.get(CONF_ROLE)
            if role in ROLES and role not in roles and described["type"] in ROLES[role]:
                described["role"] = role
                roles.add(role)
            elif role:
                unit.notes.append(f"{entry.entity_id}: the role {role} is not given")
            if entry.device_id and (device := devices.async_get(entry.device_id)) is not None:
                described["group"] = device.id
                groups.setdefault(
                    device.id,
                    {"key": device.id, "labels": {lang: clean(device.name_by_user or device.name or device.id)}},
                )
            unit.parts[part.key] = part
            fields.append(described)
    for conf in data.get(CONF_ACTIONS) or []:
        action = _action(hass, conf, lang, services, unit.notes)
        if action is not None and action.key not in unit.actions:
            unit.actions[action.key] = action
    unit.description = {
        "kind": data.get(CONF_KIND) or KIND,
        "lang": lang,
        "labels": {lang: clean(title)},
        "groups": list(groups.values()),
        "fields": fields,
        "actions": [action.action for action in unit.actions.values()],
    }
    return unit
