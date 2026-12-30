"""A heating unit's actions: a button, and a service of the owner's
choosing with the parameters Massimo's user fills in
(custom_components/massimo/units.py, unit_flow.py, unit_export.py)."""

from __future__ import annotations

import secrets
from typing import Any

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service import async_set_service_schema
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.massimo.units import SUBENTRY_UNIT, make_key, param, valid_key

from .conftest import Server, command, run_unit_action, units
from .units_common import entity, eventually, massimo_entry, unit_data, unit_subentry

ENDED = ("acknowledged", "failed", "expired")
FIELDS = {
    "temperature": {
        "name": "Temperature",
        "selector": {"number": {"min": 10, "max": 75, "step": 1, "unit_of_measurement": "°C"}},
    },
    "Mode Of Use": {"selector": {"select": {"options": ["eco", {"value": "boost", "label": "Boost"}]}}},
    "area": {"name": "Area", "selector": {"area": {}}},
    "note": {"selector": {"text": {}}},
    "advanced": {"fields": {"inner": {"selector": {"boolean": {}}}}},
}


def _named(server: Server, title: str) -> Any:
    return lambda: next((u for u in units(server) if u["label"] == title), None)


async def _run(hass: HomeAssistant, server: Server, unit: dict, key: str, params: dict | None = None) -> dict:
    """Run an action from Massimo and wait for the command's end."""
    sent = await hass.async_add_executor_job(run_unit_action, server, unit["id"], key, params)
    return await eventually(hass, lambda: command(server, sent["id"]), lambda c: c["state"] in ENDED)


def test_what_can_be_a_parameter() -> None:
    """A number, a select of one fixed option, a boolean, a text and a
    date can be filled in from Massimo; any other selector cannot, nor a
    select that takes several or free values."""
    assert param("temperature", FIELDS["temperature"], "de") == {
        "labels": {"de": "Temperature"}, "type": "number", "min": 10.0, "max": 75.0, "step": 1.0, "unit": "°C",
    }  # fmt: skip
    assert param("Mode Of Use", FIELDS["Mode Of Use"]) == {
        "labels": {"en": "Mode Of Use"},
        "type": "enum",
        "options": [{"value": "eco"}, {"value": "boost", "labels": {"en": "Boost"}}],
    }
    assert param("on", {"selector": {"boolean": {}}})["type"] == "bool"
    assert param("day", {"selector": {"date": {}}})["type"] == "date"
    assert param("area", FIELDS["area"]) is None
    assert param("many", {"selector": {"select": {"options": ["a", "b"], "multiple": True}}}) is None
    assert param("free", {"selector": {"select": {"options": ["a"], "custom_value": True}}}) is None
    assert param("bare", {}) is None
    # A field's name that is no key of Massimo's gets one made from it.
    assert not valid_key("Mode Of Use") and make_key("Mode Of Use") == "mode_of_use"
    assert make_key("Mode Of Use", {"mode_of_use"}) == "mode_of_use_2" and valid_key(make_key("Ä"))


async def test_a_button_is_pressed_from_massimo(hass: HomeAssistant, units_server: Server) -> None:
    """A button among a unit's entities is an action without parameters,
    and running it in Massimo presses it."""
    reset = entity(hass, "button", "Reset", "unknown")
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    title = f"Boiler {secrets.token_hex(3)}"
    await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, unit_data(flow, reset)),))
    pressed = async_mock_service(hass, "button", "press")
    unit = await eventually(hass, _named(units_server, title), lambda u: u and u["values"])
    assert [f["key"] for f in unit["fields"]] == [flow.id]
    assert [(a["key"], a["label"], a.get("params") or []) for a in unit["actions"]] == [(reset.id, "Reset", [])]

    done = await _run(hass, units_server, unit, reset.id)
    assert done["state"] == "acknowledged", done
    assert [call.data for call in pressed] == [{"entity_id": reset.entity_id}]


async def test_a_service_with_parameters(hass: HomeAssistant, units_server: Server, service_descriptions: None) -> None:
    """The owner adds a service as an action in the form, gives one field
    a fixed value and leaves a number and a select to the person in
    Massimo; fields that cannot be parameters are not offered. Run from
    Massimo, the service gets the parameters under its own field names."""
    calls: list[ServiceCall] = []

    async def dhw_once(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("heater", "dhw_once", dhw_once)
    async_set_service_schema(hass, "heater", "dhw_once", {"name": "Hot water once", "fields": FIELDS})
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    entry = await massimo_entry(hass, units_server, units_server.key)
    title = f"Boiler {secrets.token_hex(3)}"

    subentries = hass.config_entries.subentries
    result = await subentries.async_init((entry.entry_id, SUBENTRY_UNIT), context={"source": SOURCE_USER})
    result = await subentries.async_configure(result["flow_id"], {"name": title})
    result = await subentries.async_configure(result["flow_id"], {"entities": [flow.entity_id]})
    result = await subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.MENU
    result = await subentries.async_configure(result["flow_id"], {"next_step_id": "action"})
    result = await subentries.async_configure(result["flow_id"], {"name": "Hot water", "service": "heater.nothing"})
    assert result["errors"] == {"service": "no_service"}
    result = await subentries.async_configure(
        result["flow_id"],
        {"name": "Hot water", "service": "heater.dhw_once", "data": {"note": "from Massimo"}, "confirm": True},
    )
    assert result["step_id"] == "action_params"
    (params,) = result["data_schema"].schema.values()
    assert [option["value"] for option in params.config["options"]] == ["temperature", "Mode Of Use"]
    result = await subentries.async_configure(result["flow_id"], {"params": ["temperature", "Mode Of Use"]})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["action", "remove_action", "finish"]
    result = await subentries.async_configure(result["flow_id"], {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    unit = await eventually(hass, _named(units_server, title), lambda u: u and u["actions"])
    (action,) = unit["actions"]
    assert action["key"] == "hot_water" and action["label"] == "Hot water" and action["confirm"] is True
    assert [(p["key"], p["type"]) for p in action["params"]] == [("temperature", "number"), ("mode_of_use", "enum")]
    assert action["params"][0] | {"min": 10, "max": 75, "step": 1, "unit": "°C"} == action["params"][0]

    done = await _run(hass, units_server, unit, "hot_water", {"temperature": 55, "mode_of_use": "boost"})
    assert done["state"] == "acknowledged", done
    (call,) = calls
    assert call.data == {"temperature": 55, "Mode Of Use": "boost", "note": "from Massimo"}
    assert isinstance(call.data["temperature"], int)

    # Taken away again in the form, the action is gone from Massimo.
    (subentry,) = entry.subentries.values()
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    result = await subentries.async_configure(result["flow_id"], {"name": title})
    result = await subentries.async_configure(result["flow_id"], {"entities": [flow.entity_id]})
    result = await subentries.async_configure(result["flow_id"], {})
    result = await subentries.async_configure(result["flow_id"], {"next_step_id": "remove_action"})
    result = await subentries.async_configure(result["flow_id"], {"actions": ["hot_water"]})
    assert result["menu_options"] == ["action", "finish"]
    result = await subentries.async_configure(result["flow_id"], {"next_step_id": "finish"})
    assert result["type"] is FlowResultType.ABORT
    await eventually(hass, _named(units_server, title), lambda u: u and not u["actions"])
