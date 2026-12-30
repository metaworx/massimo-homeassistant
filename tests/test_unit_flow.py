"""The form of a heating unit: a subentry of the Massimo entry
(custom_components/massimo/unit_flow.py)."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.entity import EntityCategory

from custom_components.massimo.units import ROLES, SUBENTRY_UNIT

from .conftest import Server, has_units
from .units_common import entity, heater_device, massimo_entry

MODES = ["standby", "heating"]


def _default(result: dict[str, Any], name: str) -> Any:
    """The default a form has for a field."""
    marker = next(key for key in result["data_schema"].schema if key == name)
    return marker.default()


def _fields(result: dict[str, Any]) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


async def _start(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init((entry_id, SUBENTRY_UNIT), context={"source": SOURCE_USER})


async def _next(hass: HomeAssistant, result: dict[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_configure(result["flow_id"], user_input)


async def test_a_unit_is_added_and_changed(hass: HomeAssistant, units_server: Server) -> None:
    """The name and the devices, whose entities are suggested; the
    entities; the roles and what stays read-only. Changing the unit keeps
    its subentry, and neither reloads the entry."""
    entry = await massimo_entry(hass, units_server, units_server.key)
    coordinator = entry.runtime_data
    boiler = heater_device(hass)
    mode = entity(hass, "select", "Mode", "heating", device=boiler, attributes={"options": MODES})
    flow = entity(hass, "sensor", "Flow", "60", device=boiler, attributes={"unit_of_measurement": "°C"})
    fault = entity(
        hass, "binary_sensor", "Fault", "off", device=boiler,
        entity_category=EntityCategory.DIAGNOSTIC, original_device_class="problem",
    )  # fmt: skip
    signal = entity(hass, "sensor", "Signal", "-60", device=boiler, entity_category=EntityCategory.DIAGNOSTIC)
    lamp = entity(hass, "light", "Lamp", "on", device=boiler)

    result = await _start(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "unit"
    result = await _next(hass, result, {"name": " Pellet boiler ", "devices": [boiler.id]})
    assert result["step_id"] == "entities"
    suggested = _default(result, "entities")
    assert set(suggested) == {mode.entity_id, flow.entity_id, fault.entity_id}
    assert signal.entity_id not in suggested and lamp.entity_id not in suggested

    result = await _next(hass, result, {"entities": suggested})
    assert result["step_id"] == "roles"
    # An enum, a number and a bool between them fit every role; the select
    # is the one field that can be set.
    assert set(_fields(result)) == {*ROLES, "read_only"}
    result = await _next(hass, result, {"mode": mode.id, "fault": fault.id})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["action", "finish"]
    result = await _next(hass, result, {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "Pellet boiler"
    await hass.async_block_till_done()

    (subentry,) = entry.subentries.values()
    assert subentry.subentry_type == SUBENTRY_UNIT and subentry.title == "Pellet boiler"
    by_id = {conf["entity"]: conf for conf in subentry.data["entities"]}
    assert subentry.data["kind"] == "heat_source" and set(by_id) == {mode.id, flow.id, fault.id}
    assert by_id[mode.id] == {"entity": mode.id, "role": "mode", "writable": True}
    assert by_id[fault.id]["role"] == "fault" and by_id[flow.id]["role"] is None

    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    assert result["step_id"] == "unit" and _default(result, "name") == "Pellet boiler"
    result = await _next(hass, result, {"name": "Boiler"})
    assert set(_default(result, "entities")) == {mode.entity_id, flow.entity_id, fault.entity_id}
    result = await _next(hass, result, {"entities": [mode.entity_id, flow.entity_id]})
    result = await _next(hass, result, {"outside_temp": flow.id, "read_only": [mode.id]})
    result = await _next(hass, result, {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    (changed,) = entry.subentries.values()
    assert changed.subentry_id == subentry.subentry_id and changed.title == "Boiler"
    assert changed.data["entities"] == [
        {"entity": mode.id, "role": None, "writable": False},
        {"entity": flow.id, "role": "outside_temp", "writable": True},
    ]
    assert entry.runtime_data is coordinator, "the entry was not reloaded"


async def test_what_is_no_unit_is_said(hass: HomeAssistant, units_server: Server) -> None:
    """No entity, an entity of Massimo's own, and one entity in two roles
    are errors of their step."""
    entry = await massimo_entry(hass, units_server, units_server.key)
    state = entity(hass, "sensor", "State", "ok")
    own = next(e for e in hass.states.async_all("sensor") if e.entity_id != state.entity_id)

    result = await _next(hass, await _start(hass, entry.entry_id), {"name": "Boiler"})
    result = await _next(hass, result, {"entities": []})
    assert result["errors"] == {"entities": "no_entities"}
    result = await _next(hass, result, {"entities": [own.entity_id]})
    assert result["errors"] == {"entities": "own_entity"}
    result = await _next(hass, result, {"entities": [state.entity_id]})
    assert result["step_id"] == "roles"
    result = await _next(hass, result, {"activity": state.id, "state": state.id})
    assert result["errors"] == {"base": "role_twice"}
    result = await _next(hass, result, {"state": state.id})
    result = await _next(hass, result, {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_key_typed_by_hand_adds_no_unit(hass: HomeAssistant, units_server: Server) -> None:
    """Massimo takes a unit from a registered integration's key alone."""
    entry = await massimo_entry(hass, units_server, units_server.typed_key)
    result = await _start(hass, entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "units_need_registration"


async def test_a_massimo_without_units_adds_none(
    hass: HomeAssistant, massimo_server: Server, socket_enabled: None
) -> None:
    """Before Massimo 0.23 the form says so and makes no unit. Tested
    where the tests' Massimo has no units, until every channel has them."""
    if has_units(massimo_server):
        pytest.skip("this Massimo has heating units")
    entry = await massimo_entry(hass, massimo_server, massimo_server.key)
    result = await _start(hass, entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "units_need_massimo"


async def test_a_thermostats_fields_are_chosen_one_by_one(hass: HomeAssistant, units_server: Server) -> None:
    """A climate entity gives several fields: the roles and the
    read-only tick are offered for each, and kept with the entity."""
    entry = await massimo_entry(hass, units_server, units_server.key)
    room = entity(
        hass, "climate", "Room", "heat",
        attributes={"hvac_modes": ["off", "heat"], "min_temp": 5, "max_temp": 30, "supported_features": 1},
    )  # fmt: skip
    mode, target, measured = (f"{room.id}:{part}" for part in ("hvac_mode", "temperature", "current_temperature"))

    result = await _next(hass, await _start(hass, entry.entry_id), {"name": "Heating"})
    result = await _next(hass, result, {"entities": [room.entity_id]})
    offered = {str(key): value for key, value in result["data_schema"].schema.items()}
    assert [o["value"] for o in offered["mode"].config["options"]] == [mode]
    assert [o["value"] for o in offered["room_temp"].config["options"]] == [target, measured]
    assert [o["value"] for o in offered["read_only"].config["options"]] == [mode, target]
    result = await _next(
        hass, result, {"mode": mode, "room_target": target, "room_temp": measured, "read_only": [mode]}
    )
    result = await _next(hass, result, {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    (subentry,) = entry.subentries.values()
    assert subentry.data["entities"] == [
        {
            "entity": room.id,
            "role": None,
            "writable": True,
            "parts": {
                "hvac_mode": {"role": "mode", "writable": False},
                "temperature": {"role": "room_target", "writable": True},
                "current_temperature": {"role": "room_temp", "writable": True},
            },
        }
    ]
    # Changing the unit offers what was chosen.
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    result = await _next(hass, result, {"name": "Heating"})
    result = await _next(hass, result, {"entities": [room.entity_id]})
    assert _default(result, "read_only") == [mode]
    suggested = {str(key): key.description for key in result["data_schema"].schema if str(key) in ("mode", "room_temp")}
    assert suggested == {"mode": {"suggested_value": mode}, "room_temp": {"suggested_value": measured}}
