"""The form of a heating unit: a subentry of the Massimo entry.

The owner names the unit and picks the entities Massimo is to show, from
any device: a heat source is often several devices in Home Assistant. Then
the roles, by which Massimo knows the operating mode or the fault among
the fields, and which of the fields that can be set Massimo's users may not
set.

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
    CONF_ENTITIES,
    CONF_ENTITY,
    CONF_KIND,
    CONF_ROLE,
    CONF_WRITABLE,
    FIELD_DOMAINS,
    KIND,
    MAX_FIELDS,
    ROLES,
    field_type,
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

    def _start(self) -> SubentryFlowResult | None:
        """The abort where Massimo would take no unit of this entry."""
        self.entities, self.roles, self.read_only, self.kept = [], {}, set(), {}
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
                    entry.domain in FIELD_DOMAINS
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
            selector.EntitySelectorConfig(multiple=True, filter=[{"domain": sorted(FIELD_DOMAINS)}])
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
                return self._done(
                    [
                        {
                            CONF_ENTITY: entry.id,
                            CONF_ROLE: by_entity.get(entry.entity_id),
                            CONF_WRITABLE: entry.entity_id not in read_only,
                        }
                        for entry in entries
                    ]
                )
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

    def _done(self, entities: list[dict[str, Any]]) -> SubentryFlowResult:
        """The unit made, or changed without reloading the entry: the
        exporter takes it up."""
        data = self.kept | {CONF_KIND: self.kept.get(CONF_KIND) or KIND, CONF_ENTITIES: entities}
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_entry(), self._get_reconfigure_subentry(), title=self.name, data=data
            )
        return self.async_create_entry(title=self.name, data=data)
