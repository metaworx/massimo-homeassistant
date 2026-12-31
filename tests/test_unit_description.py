"""Home Assistant entities as a heating unit's description and values
(custom_components/massimo/units.py), and Massimo taking what is built."""

from __future__ import annotations

import secrets

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.massimo.api import MassimoClient
from custom_components.massimo.units import (
    EMPTY,
    MAX_FIELDS,
    TOO_MANY_FIELDS,
    Call,
    build,
    check,
    description_language,
    source_key,
)

from .conftest import Server, unit
from .units_common import entity, heater_device, unit_data

MODES = ["standby", "heating", "hot_water"]


def _heater(hass: HomeAssistant) -> dict:
    """One entity of each kind a field is made of, by a short name."""
    boiler, buffer = heater_device(hass, "Boiler"), heater_device(hass, "Buffer")
    return {
        "mode": entity(hass, "select", "Mode", "heating", device=boiler, attributes={"options": MODES}),
        "activity": entity(
            hass, "sensor", "Activity", "standby", device=boiler, attributes={"options": MODES, "device_class": "enum"}
        ),
        "flow": entity(hass, "sensor", "Flow", "61.5", device=boiler, attributes={"unit_of_measurement": "°C"}),
        "serviced": entity(
            hass, "sensor", "Serviced", "2026-11-02", device=boiler, attributes={"device_class": "date"}
        ),
        "note": entity(hass, "sensor", "Note", "all well", device=boiler),
        "fault": entity(hass, "binary_sensor", "Fault", "off", device=boiler),
        "once": entity(hass, "switch", "Hot water once", "off", device=buffer),
        "target": entity(
            hass,
            "number",
            "Target",
            "55",
            device=buffer,
            attributes={"min": 10, "max": 75, "step": 0.5, "unit_of_measurement": "°C"},
        ),
        "holiday": entity(hass, "date", "Holiday until", "2027-01-06", device=buffer),
        "label": entity(hass, "text", "Label", "cellar", device=buffer),
    }


async def test_each_kind_of_entity_is_its_field(hass: HomeAssistant) -> None:
    """Every row of the plan's table: the type, the bounds, the unit of
    measure, whether it can be set and by which service, and its value."""
    heater = _heater(hass)
    made = build(hass, "u1", "Pellet boiler", unit_data(*heater.values(), roles={heater["mode"].id: "mode"}))
    assert made.problem is None and made.notes == []
    described = made.description
    assert described["kind"] == "heat_source" and described["lang"] == "en"
    assert described["labels"] == {"en": "Pellet boiler"}
    assert [g["labels"]["en"] for g in described["groups"]] == ["Boiler", "Buffer"]
    fields = {name: next(f for f in described["fields"] if f["key"] == e.id) for name, e in heater.items()}

    assert fields["mode"]["type"] == "enum" and fields["mode"]["role"] == "mode" and fields["mode"]["writable"]
    assert [o["value"] for o in fields["mode"]["options"]] == MODES
    assert fields["mode"]["labels"] == {"en": "Mode"} and fields["mode"]["group"] == described["groups"][0]["key"]
    assert fields["activity"]["type"] == "enum" and "writable" not in fields["activity"]
    assert fields["flow"] == {
        "key": heater["flow"].id, "labels": {"en": "Flow"}, "type": "number", "unit": "°C",
        "group": described["groups"][0]["key"],
    }  # fmt: skip
    assert fields["serviced"]["type"] == "date" and "writable" not in fields["serviced"]
    assert fields["note"]["type"] == "text"
    assert fields["fault"]["type"] == "bool" and "writable" not in fields["fault"]
    assert fields["once"]["type"] == "bool" and fields["once"]["writable"]
    target = fields["target"]
    assert (target["type"], target["min"], target["max"], target["step"], target["unit"]) == (
        "number",
        10,
        75,
        0.5,
        "°C",
    )
    assert fields["holiday"]["type"] == "date" and fields["holiday"]["writable"]
    assert fields["label"]["type"] == "text" and fields["label"]["writable"]

    assert made.values(hass) == {
        heater["mode"].id: "heating",
        heater["activity"].id: "standby",
        heater["flow"].id: 61.5,
        heater["serviced"].id: "2026-11-02",
        heater["note"].id: "all well",
        heater["fault"].id: False,
        heater["once"].id: False,
        heater["target"].id: 55.0,
        heater["holiday"].id: "2027-01-06",
        heater["label"].id: "cellar",
    }

    def call(name: str, value: object) -> Call:
        return made.parts[heater[name].id].write(value)  # type: ignore[misc]

    assert call("mode", "standby") == Call("select", "select_option", {"option": "standby"}, heater["mode"].entity_id)
    assert call("once", True) == Call("switch", "turn_on", {}, heater["once"].entity_id)
    assert call("once", False).service == "turn_off"
    assert call("target", 60.5) == Call("number", "set_value", {"value": 60.5}, heater["target"].entity_id)
    assert call("holiday", "2027-02-01").data == {"date": "2027-02-01"}
    assert call("label", "attic").data == {"value": "attic"}
    assert made.parts[heater["flow"].id].write is None


async def test_what_the_owner_left_read_only_cannot_be_set(hass: HomeAssistant) -> None:
    """A field the owner did not tick as writable is not, and has no call."""
    mode = entity(hass, "select", "Mode", "heating", attributes={"options": MODES})
    made = build(hass, "u1", "Boiler", unit_data(mode, read_only=(mode.id,)))
    assert "writable" not in made.description["fields"][0] and made.parts[mode.id].write is None
    assert "group" not in made.description["fields"][0] and made.description["groups"] == []


async def test_an_enum_massimo_cannot_take_is_a_text(hass: HomeAssistant) -> None:
    """More than 50 options, an option twice, an empty one or one with a
    control character: a text to read, with no options and no setting."""
    cases = {
        "many": [f"o{n}" for n in range(51)],
        "twice": ["a", "b", "a"],
        "empty": ["a", ""],
        "control": ["a", "b\x1b[0m"],
    }
    entries = [
        entity(hass, "select", name, options[0], attributes={"options": options}) for name, options in cases.items()
    ]
    made = build(hass, "u1", "Boiler", unit_data(*entries))
    for described in made.description["fields"]:
        assert described["type"] == "text" and "options" not in described and "writable" not in described
    assert all(part.write is None for part in made.parts.values())
    assert made.values(hass)[entries[0].id] == "o0"


async def test_a_step_that_does_not_fit_min_is_left_out(hass: HomeAssistant) -> None:
    """Massimo counts steps from min; a step min is no multiple of would
    refuse values the entity takes."""
    fits = entity(hass, "number", "Fits", "5", attributes={"min": 5, "max": 30, "step": 0.5})
    not_so = entity(hass, "number", "Not so", "5", attributes={"min": 5.2, "max": 30, "step": 0.5})
    from_zero = entity(hass, "number", "From zero", "5", attributes={"max": 400, "step": 5})
    fields = build(hass, "u1", "Boiler", unit_data(fits, not_so, from_zero)).description["fields"]
    assert fields[0]["step"] == 0.5
    assert "step" not in fields[1] and fields[1]["min"] == 5.2
    assert fields[2]["step"] == 5 and "min" not in fields[2]


async def test_names_in_massimos_languages(hass: HomeAssistant) -> None:
    """A translated name and a translated option go in each language Home
    Assistant has them in; a name the owner gave, and one with a
    placeholder, are the registry's alone."""
    mode = entity(hass, "select", "Mode", "heating", attributes={"options": MODES}, translation_key="mode")
    mine = entity(hass, "select", "Other", "heating", attributes={"options": MODES}, translation_key="other")
    mine = er.async_get(hass).async_update_entity(mine.entity_id, name="My own")
    numbered = entity(hass, "sensor", "Zone 1", "x", translation_key="zone")
    texts = {
        "de": {
            "component.heater.entity.select.mode.name": "Betriebswahl",
            "component.heater.entity.select.mode.state.heating": "Heizbetrieb",
            "component.heater.entity.select.other.name": "Anderes",
            "component.heater.entity.sensor.zone.name": "Zone {number}",
        },
        "en": {"component.heater.entity.select.mode.state.heating": "Heating"},
    }
    fields = build(hass, "u1", "Boiler", unit_data(mode, mine, numbered), texts).description["fields"]
    assert fields[0]["labels"] == {"en": "Mode", "de": "Betriebswahl"}
    heating = next(o for o in fields[0]["options"] if o["value"] == "heating")
    assert heating["labels"] == {"de": "Heizbetrieb", "en": "Heating"}
    assert "labels" not in next(o for o in fields[0]["options"] if o["value"] == "standby")
    assert fields[1]["labels"] == {"en": "My own"}
    assert fields[2]["labels"] == {"en": "Zone 1"}


async def test_a_language_massimo_does_not_keep_goes_under_en(hass: HomeAssistant) -> None:
    """Massimo keeps six languages: a variant goes under its primary
    subtag, any other language's names under en, so that none is lost."""
    assert description_language("de-CH") == "de" and description_language("en-GB") == "en"
    assert description_language("es") == "en" and description_language("pt-BR") == "en"
    hass.config.language = "es"
    mode = entity(hass, "select", "Modo", "heating", attributes={"options": MODES})
    described = build(hass, "u1", "Caldera", unit_data(mode)).description
    assert described["lang"] == "en" and described["labels"] == {"en": "Caldera"}
    assert described["fields"][0]["labels"] == {"en": "Modo"}


async def test_a_state_without_a_value_is_left_out(hass: HomeAssistant) -> None:
    """Unknown, unavailable, no option, no number: no value is sent, since
    one bad value refuses a whole patch; the unit is unavailable only when
    every entity is."""
    mode = entity(hass, "select", "Mode", "party", attributes={"options": MODES})
    flow = entity(hass, "sensor", "Flow", "unknown", attributes={"unit_of_measurement": "°C"})
    back = entity(hass, "sensor", "Return", "nan", attributes={"unit_of_measurement": "°C"})
    fault = entity(hass, "binary_sensor", "Fault", "unavailable")
    gone = entity(hass, "sensor", "Gone", None, capabilities={"state_class": "measurement"})
    made = build(hass, "u1", "Boiler", unit_data(mode, flow, back, fault, gone))
    assert made.values(hass) == {}
    assert made.description["fields"][-1]["type"] == "number"
    assert made.available(hass)
    for entry in (mode, flow, back):
        hass.states.async_set(entry.entity_id, "unavailable")
    assert not made.available(hass)


async def test_roles_once_and_of_a_fitting_type(hass: HomeAssistant) -> None:
    """A role given twice, or to a field of another type, is not sent, and
    the unit says so."""
    mode = entity(hass, "select", "Mode", "heating", attributes={"options": MODES})
    other = entity(hass, "select", "Other", "heating", attributes={"options": MODES})
    flow = entity(hass, "sensor", "Flow", "40", attributes={"unit_of_measurement": "°C"})
    roles = {mode.id: "mode", other.id: "mode", flow.id: "fault"}
    made = build(hass, "u1", "Boiler", unit_data(mode, other, flow, roles=roles))
    assert [f.get("role") for f in made.description["fields"]] == ["mode", None, None]
    assert len(made.notes) == 2


async def test_what_is_no_field_and_the_bounds(hass: HomeAssistant) -> None:
    """A domain that is no field is noted and left out; a unit of nothing,
    and one of more fields than Massimo takes, are not sent."""
    light = entity(hass, "light", "Lamp", "on")
    made = build(hass, "u1", "Boiler", unit_data(light) | {"kind": "heat_source"})
    assert made.problem == EMPTY and len(made.notes) == 1
    data = {"entities": [{"entity": "0" * 32}]}
    assert build(hass, "u1", "Boiler", data).notes == [f"{'0' * 32}: the entity is gone"]
    many = {"fields": [{"key": f"f{n}", "type": "bool"} for n in range(MAX_FIELDS + 1)]}
    assert check(many) == TOO_MANY_FIELDS
    assert source_key("01JABCDEFGHJKMNPQRSTVWXYZ0") == "01jabcdefghjkmnpqrstvwxyz0"


async def test_massimo_takes_what_is_built(hass: HomeAssistant, units_server: Server) -> None:
    """The description and the values of every kind of field, put to a
    real server and read back as the owner."""
    heater = _heater(hass)
    texts = {"de": {"component.sensor.entity_component._.state.standby": "Bereit"}}
    made = build(hass, f"t-{secrets.token_hex(4)}", "Pellet boiler", unit_data(*heater.values()), texts)
    async with aiohttp.ClientSession() as session:
        client = MassimoClient(session, units_server.url, units_server.key)
        put = await client.put_unit(made.key, made.description)
        try:
            await client.patch_unit_state(made.key, made.values(hass), made.available(hass))
            seen = await hass.async_add_executor_job(unit, units_server, put["id"])
        finally:
            await client.delete_unit(made.key)
    assert seen and seen["label"] == "Pellet boiler" and seen["values"] == made.values(hass)
    assert [g["label"] for g in seen["groups"]] == ["Boiler", "Buffer"]
    assert {f["key"]: f["type"] for f in seen["fields"]} == {p.key: p.field["type"] for p in made.parts.values()}


async def test_an_unavailable_entity_keeps_its_field(hass: HomeAssistant) -> None:
    """An unavailable entity has lost its options and its unit of
    measure; built again from the unit before, its field stays as it was,
    so that Massimo keeps its value."""
    mode = entity(hass, "select", "Mode", "heating", attributes={"options": MODES})
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    data = unit_data(mode, flow, roles={mode.id: "mode"})
    first = build(hass, "u1", "Boiler", data)
    for entry in (mode, flow):
        hass.states.async_set(entry.entity_id, "unavailable")
    assert build(hass, "u1", "Boiler", data).description != first.description
    again = build(hass, "u1", "Boiler", data, None, first)
    assert again.description == first.description
    assert again.parts[mode.id].write is not None and again.values(hass) == {}
