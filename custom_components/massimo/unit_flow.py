"""The form of a heating unit: a subentry of the Massimo entry.

The owner names the unit and picks the entities Massimo is to show, from
any device: a heat source is often several devices in Home Assistant. Then
the roles, by which Massimo knows the operating mode or the fault among
the fields, and which of the fields that can be set Massimo's users may not
set. Last come the unit's actions: a button among the entities is one by
itself, and the owner may add services and scripts, with the fields of
theirs that the person in Massimo fills in.

A unit is added only where Massimo has heating units (its feature
``units``, Massimo 0.23) and the entry's key is a registered
integration's: Massimo takes a unit from no other key. The form ends
without reloading the entry; the exporter takes the unit up
(unit_export.py).
"""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState, ConfigSubentryFlow, SubentryFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import DOMAIN
from .units import (
    BUTTON_DOMAINS,
    CONF_ACTIONS,
    CONF_CONFIRM,
    CONF_DATA,
    CONF_ENTITIES,
    CONF_ENTITY,
    CONF_KEY,
    CONF_KIND,
    CONF_PARAMS,
    CONF_ROLE,
    CONF_SERVICE,
    CONF_TARGET,
    CONF_WRITABLE,
    ENTITY_DOMAINS,
    KIND,
    MAX_ACTIONS,
    MAX_FIELDS,
    MAX_PARAMS,
    ROLES,
    async_services,
    field_type,
    make_key,
    param,
    service_fields,
    valid_key,
)

CONF_DEVICES = "devices"
CONF_READ_ONLY = "read_only"

# Why no unit can be added or changed now.
NOT_LOADED = "not_loaded"
NEED_MASSIMO = "units_need_massimo"
NEED_REGISTRATION = "units_need_registration"


class UnitSubentryFlow(ConfigSubentryFlow):
    """Add a heating unit, or change one."""

    name: str = ""
    # The entities picked, by their entity ids, and the roles and the
    # read-only ones of a unit that is changed, by registry ids.
    entities: list[str]
    roles: dict[str, str]
    read_only: set[str]
    kept: dict[str, Any]
    # The fields as the roles' step left them, the actions of the owner's
    # making, and the one being added.
    fields: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    action: dict[str, Any]

    def _start(self) -> SubentryFlowResult | None:
        """The abort where Massimo would take no unit of this entry."""
        self.entities, self.roles, self.read_only, self.kept = [], {}, set(), {}
        self.fields, self.actions, self.action = [], [], {}
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason=NOT_LOADED)
        coordinator = entry.runtime_data
        if not coordinator.data.feature("units"):
            return self.async_abort(reason=NEED_MASSIMO)
        if coordinator.integration is None:
            return self.async_abort(reason=NEED_REGISTRATION)
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """A new unit."""
        return self._start() or await self.async_step_unit()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """A unit there is, with what it has as the form's defaults."""
        if abort := self._start():
            return abort
        subentry = self._get_reconfigure_subentry()
        registry = er.async_get(self.hass)
        self.name = subentry.title
        self.kept = dict(subentry.data)
        self.actions = [dict(action) for action in subentry.data.get(CONF_ACTIONS) or []]
        for conf in subentry.data.get(CONF_ENTITIES) or []:
            if (entry := registry.entities.get_entry(conf.get(CONF_ENTITY, ""))) is None:
                continue
            self.entities.append(entry.entity_id)
            if conf.get(CONF_ROLE):
                self.roles[conf[CONF_ROLE]] = entry.id
            if not conf.get(CONF_WRITABLE, True):
                self.read_only.add(entry.id)
        return await self.async_step_unit()

    async def async_step_unit(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The unit's name, and the devices whose entities are suggested."""
        if user_input is not None and (name := (user_input.get(CONF_NAME) or "").strip()):
            self.name = name
            suggested = self._suggested(user_input.get(CONF_DEVICES) or [])
            self.entities = list(dict.fromkeys(self.entities + suggested))
            return await self.async_step_entities()
        fields: dict[Any, Any] = {
            probatio.Required(CONF_NAME, default=self.name or probatio.UNDEFINED): str,
            probatio.Optional(CONF_DEVICES): selector.DeviceSelector(selector.DeviceSelectorConfig(multiple=True)),
        }
        return self.async_show_form(step_id="unit", data_schema=probatio.Schema(fields))

    def _suggested(self, devices: list[str]) -> list[str]:
        """The entities of the devices that are suggested: those of no
        entity category, and the diagnostic ones that say a problem."""
        registry = er.async_get(self.hass)
        out = []
        for device in devices:
            for entry in er.async_entries_for_device(registry, device):
                problem = (entry.device_class or entry.original_device_class) == "problem"
                if (
                    entry.domain in ENTITY_DOMAINS
                    and entry.platform != DOMAIN
                    and (entry.entity_category is None or problem)
                ):
                    out.append(entry.entity_id)
        return out

    async def async_step_entities(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The entities that are the unit's fields."""
        errors = {}
        if user_input is not None:
            self.entities = list(user_input.get(CONF_ENTITIES) or [])
            if not (errors := self._check_entities()):
                return await self.async_step_roles()
        entities = selector.EntitySelector(
            selector.EntitySelectorConfig(multiple=True, filter=[{"domain": sorted(ENTITY_DOMAINS)}])
        )
        fields: dict[Any, Any] = {probatio.Required(CONF_ENTITIES, default=self.entities): entities}
        return self.async_show_form(step_id="entities", data_schema=probatio.Schema(fields), errors=errors)

    def _check_entities(self) -> dict[str, str]:
        """Why the entities picked are no unit."""
        registry = er.async_get(self.hass)
        entries = [registry.async_get(entity_id) for entity_id in self.entities]
        if not entries:
            return {CONF_ENTITIES: "no_entities"}
        if len(entries) > MAX_FIELDS:
            return {CONF_ENTITIES: "too_many_entities"}
        if any(entry is None for entry in entries):
            return {CONF_ENTITIES: "no_unique_id"}
        if any(entry.platform == DOMAIN for entry in entries if entry):
            return {CONF_ENTITIES: "own_entity"}
        return {}

    async def async_step_roles(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Which field is which to Massimo, and which stay read-only."""
        registry = er.async_get(self.hass)
        entries = [entry for entity_id in self.entities if (entry := registry.async_get(entity_id))]
        types = {entry.entity_id: field_type(self.hass, entry.id) for entry in entries}
        ids = {entry.entity_id: entry.id for entry in entries}
        errors = {}
        if user_input is not None:
            chosen = {role: user_input[role] for role in ROLES if user_input.get(role)}
            if len(set(chosen.values())) != len(chosen):
                errors["base"] = "role_twice"
            else:
                by_entity = {entity_id: role for role, entity_id in chosen.items()}
                read_only = set(user_input.get(CONF_READ_ONLY) or [])
                self.fields = [
                    {
                        CONF_ENTITY: entry.id,
                        CONF_ROLE: by_entity.get(entry.entity_id),
                        CONF_WRITABLE: entry.entity_id not in read_only,
                    }
                    for entry in entries
                ]
                return await self.async_step_actions()
        by_id = {entry.id: entry.entity_id for entry in entries}
        fields: dict[Any, Any] = {}
        for role, fitting in ROLES.items():
            offered = [entity_id for entity_id, kind in types.items() if kind and kind[0] in fitting]
            if not offered:
                continue
            default = by_id.get(self.roles.get(role, ""))
            fields[probatio.Optional(role, description={"suggested_value": default} if default else None)] = (
                selector.EntitySelector(selector.EntitySelectorConfig(include_entities=offered))
            )
        writable = [entity_id for entity_id, kind in types.items() if kind and kind[1]]
        if writable:
            default = [entity_id for entity_id in writable if ids[entity_id] in self.read_only]
            fields[probatio.Optional(CONF_READ_ONLY, default=default)] = selector.EntitySelector(
                selector.EntitySelectorConfig(include_entities=writable, multiple=True)
            )
        return self.async_show_form(step_id="roles", data_schema=probatio.Schema(fields), errors=errors)

    async def async_step_actions(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The unit's actions: add one, remove some, or finish. A button
        among the entities is an action by itself."""
        options = ["finish"]
        if self._buttons() + len(self.actions) < MAX_ACTIONS:
            options.insert(0, "action")
        if self.actions:
            options.insert(-1, "remove_action")
        names = [str(action.get(CONF_NAME) or action[CONF_KEY]) for action in self.actions]
        return self.async_show_menu(
            step_id="actions",
            menu_options=options,
            description_placeholders={"count": str(self._buttons()), "actions": ", ".join(names) or "–"},
        )

    def _buttons(self) -> int:
        return sum(entity_id.partition(".")[0] in BUTTON_DOMAINS for entity_id in self.entities)

    async def async_step_action(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """An action of the owner's making: a service or a script, what
        it acts on, and the data it always gets."""
        errors: dict[str, str] = {}
        registry = er.async_get(self.hass)
        if user_input is not None:
            name = (user_input.get(CONF_NAME) or "").strip()
            service = (user_input.get(CONF_SERVICE) or "").strip().lower()
            taken = {action[CONF_KEY] for action in self.actions}
            key = (user_input.get(CONF_KEY) or "").strip() or make_key(name, taken)
            target = registry.async_get(user_input[CONF_TARGET]) if user_input.get(CONF_TARGET) else None
            data = user_input.get(CONF_DATA) or {}
            domain, _, called = service.partition(".")
            if not name:
                errors[CONF_NAME] = "no_name"
            elif not called or not self.hass.services.has_service(domain, called):
                errors[CONF_SERVICE] = "no_service"
            elif not valid_key(key):
                errors[CONF_KEY] = "bad_key"
            elif key in taken:
                errors[CONF_KEY] = "key_taken"
            elif user_input.get(CONF_TARGET) and target is None:
                errors[CONF_TARGET] = "no_unique_id"
            elif not isinstance(data, dict):
                errors[CONF_DATA] = "bad_data"
            else:
                self.action = {
                    CONF_KEY: key,
                    CONF_NAME: name,
                    CONF_CONFIRM: bool(user_input.get(CONF_CONFIRM)),
                    CONF_SERVICE: service,
                    CONF_TARGET: target.id if target else None,
                    CONF_DATA: data,
                    CONF_PARAMS: [],
                }
                return await self.async_step_action_params()
        services = sorted(
            f"{domain}.{service}"
            for domain, services in self.hass.services.async_services().items()
            for service in services
        )
        fields: dict[Any, Any] = {
            probatio.Required(CONF_NAME): str,
            probatio.Required(CONF_SERVICE): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=services, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN
                )
            ),
            probatio.Optional(CONF_TARGET): selector.EntitySelector(),
            probatio.Optional(CONF_DATA): selector.ObjectSelector(),
            probatio.Optional(CONF_CONFIRM, default=False): bool,
            probatio.Optional(CONF_KEY): str,
        }
        schema = self.add_suggested_values_to_schema(probatio.Schema(fields), user_input or {})
        return self.async_show_form(step_id="action", data_schema=schema, errors=errors)

    async def _offered(self) -> dict[str, str]:
        """The fields of the action's service that the person in Massimo
        can fill in, with their names: those the owner gave no fixed
        value, and whose selector Massimo has a type for."""
        service = self.action[CONF_SERVICE]
        described = (await async_services(self.hass, [service])).get(service)
        return {
            name: str(spec.get("name") or name)
            for name, spec in service_fields(described).items()
            if name not in self.action[CONF_DATA] and param(name, spec) is not None
        }

    async def async_step_action_params(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Which fields of the service the person in Massimo fills in; a
        service without such a field has none to choose."""
        offered = await self._offered()
        errors: dict[str, str] = {}
        if user_input is not None or not offered:
            params = [name for name in (user_input or {}).get(CONF_PARAMS) or [] if name in offered]
            if len(params) > MAX_PARAMS:
                errors[CONF_PARAMS] = "too_many_params"
            else:
                self.actions.append(self.action | {CONF_PARAMS: params})
                self.action = {}
                return await self.async_step_actions()
        options = [selector.SelectOptionDict(value=name, label=label) for name, label in offered.items()]
        fields: dict[Any, Any] = {
            probatio.Optional(CONF_PARAMS, default=[]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True)
            )
        }
        return self.async_show_form(
            step_id="action_params",
            data_schema=probatio.Schema(fields),
            errors=errors,
            description_placeholders={"name": self.action[CONF_NAME], "service": self.action[CONF_SERVICE]},
        )

    async def async_step_remove_action(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Take actions of the owner's making away."""
        if user_input is not None:
            gone = set(user_input.get(CONF_ACTIONS) or [])
            self.actions = [action for action in self.actions if action[CONF_KEY] not in gone]
            return await self.async_step_actions()
        options = [
            selector.SelectOptionDict(value=action[CONF_KEY], label=str(action.get(CONF_NAME) or action[CONF_KEY]))
            for action in self.actions
        ]
        fields: dict[Any, Any] = {
            probatio.Optional(CONF_ACTIONS, default=[]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True)
            )
        }
        return self.async_show_form(step_id="remove_action", data_schema=probatio.Schema(fields))

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The unit made, or changed without reloading the entry: the
        exporter takes it up."""
        data = self.kept | {
            CONF_KIND: self.kept.get(CONF_KIND) or KIND,
            CONF_ENTITIES: self.fields,
            CONF_ACTIONS: self.actions,
        }
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_entry(), self._get_reconfigure_subentry(), title=self.name, data=data
            )
        return self.async_create_entry(title=self.name, data=data)
