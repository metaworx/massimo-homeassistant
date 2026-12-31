"""A thermostat or a water heater as a heating unit's fields: one entity
gives several, each a part of it (custom_components/massimo/units.py)."""

from __future__ import annotations

import secrets

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.massimo.units import build, entity_fields

from .conftest import Server, command, set_unit_field, units
from .units_common import entity, eventually, massimo_entry, unit_data, unit_subentry

ENDED = ("acknowledged", "failed", "expired")
CLIMATE = {
    "hvac_modes": ["off", "heat", "auto"],
    "preset_modes": ["eco", "comfort"],
    "preset_mode": "eco",
    "min_temp": 5,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "temperature": 21,
    "current_temperature": 19.5,
    "supported_features": 17,
}


async def test_a_thermostat_is_set_from_massimo(hass: HomeAssistant, units_server: Server) -> None:
    """A climate entity's mode, preset, target and what it measures are
    fields of the unit; the mode and the target set in Massimo call the
    entity's services; what it does now is a field once it does
    something."""
    room = entity(hass, "climate", "Living room", "heat", attributes=CLIMATE)
    data = unit_data(room)
    data["entities"][0]["parts"] = {
        "hvac_mode": {"role": "mode", "writable": True},
        "temperature": {"role": "room_target", "writable": True},
        "current_temperature": {"role": "room_temp", "writable": True},
        "preset_mode": {"role": None, "writable": False},
    }
    title = f"Heating {secrets.token_hex(3)}"
    await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, data),))
    calls = {
        name: async_mock_service(hass, "climate", name)
        for name in ("set_hvac_mode", "set_temperature", "set_preset_mode")
    }
    read = lambda: next((u for u in units(units_server) if u["label"] == title), None)  # noqa: E731
    unit = await eventually(hass, read, lambda u: u and len(u["values"]) == 4)

    key = lambda part: f"{room.id}:{part}"  # noqa: E731
    fields = {f["key"]: f for f in unit["fields"]}
    assert list(fields) == [key(p) for p in ("hvac_mode", "preset_mode", "temperature", "current_temperature")]
    assert unit["values"] == {
        key("hvac_mode"): "heat", key("preset_mode"): "eco", key("temperature"): 21, key("current_temperature"): 19.5,
    }  # fmt: skip
    mode, target = fields[key("hvac_mode")], fields[key("temperature")]
    assert mode["type"] == "enum" and mode["role"] == "mode" and mode["writable"] is True
    assert [o["value"] for o in mode["options"]] == ["off", "heat", "auto"]
    assert mode["label"] == "Living room Mode" and target["label"] == "Living room Target temperature"
    assert target | {"type": "number", "min": 5, "max": 30, "step": 0.5, "unit": "°C", "role": "room_target"} == target
    assert fields[key("preset_mode")]["writable"] is False, "the owner left it read-only"
    assert fields[key("current_temperature")]["writable"] is False

    for part, value, service, sent in (
        ("hvac_mode", "auto", "set_hvac_mode", {"hvac_mode": "auto"}),
        ("temperature", 22.5, "set_temperature", {"temperature": 22.5}),
    ):
        made = await hass.async_add_executor_job(set_unit_field, units_server, unit["id"], key(part), value)
        done = await eventually(hass, lambda: command(units_server, made["id"]), lambda c: c["state"] in ENDED)  # noqa: B023
        assert done["state"] == "acknowledged", done
        (call,) = calls[service]
        assert call.data == sent | {"entity_id": room.entity_id}
    assert not calls["set_preset_mode"]

    hass.states.async_set(room.entity_id, "heat", CLIMATE | {"hvac_action": "heating", "temperature": 22.5})
    unit = await eventually(hass, read, lambda u: u["values"].get(key("hvac_action")) == "heating")
    assert unit["values"][key("temperature")] == 22.5
    # It stays a field while the thermostat is idle and says nothing.
    hass.states.async_set(room.entity_id, "off", CLIMATE)
    unit = await eventually(hass, read, lambda u: u["values"].get(key("hvac_mode")) == "off")
    assert key("hvac_action") in {f["key"] for f in unit["fields"]}


async def test_only_what_an_entity_supports(hass: HomeAssistant) -> None:
    """A thermostat without presets and without a target has neither
    field; a water heater has its operation, its target and what it
    measures, and the form offers each by itself."""
    plain = entity(hass, "climate", "Plain", "off", attributes={"hvac_modes": ["off", "heat"], "supported_features": 0})
    tank = entity(
        hass, "water_heater", "Tank", "eco",
        attributes={
            "operation_list": ["eco", "performance"], "min_temp": 30, "max_temp": 65,
            "temperature": 50, "current_temperature": 47, "supported_features": 3,
        },
    )  # fmt: skip
    unit = build(hass, "u1", "Heating", unit_data(plain, tank))
    assert list(unit.parts) == [
        f"{plain.id}:hvac_mode", f"{plain.id}:current_temperature",
        f"{tank.id}:operation_mode", f"{tank.id}:temperature", f"{tank.id}:current_temperature",
    ]  # fmt: skip
    assert unit.values(hass) == {
        f"{plain.id}:hvac_mode": "off", f"{tank.id}:operation_mode": "eco",
        f"{tank.id}:temperature": 50.0, f"{tank.id}:current_temperature": 47.0,
    }  # fmt: skip
    call = unit.parts[f"{tank.id}:operation_mode"].write("performance")
    assert (call.domain, call.service, call.data) == (
        "water_heater",
        "set_operation_mode",
        {"operation_mode": "performance"},
    )
    call = unit.parts[f"{tank.id}:temperature"].write(55)
    assert (call.service, call.data, call.entity_id) == ("set_temperature", {"temperature": 55}, tank.entity_id)
    assert unit.parts[f"{tank.id}:current_temperature"].write is None
    assert entity_fields(hass, tank.id) == [
        (f"{tank.id}:operation_mode", "Tank Operation mode", "enum", True),
        (f"{tank.id}:temperature", "Tank Target temperature", "number", True),
        (f"{tank.id}:current_temperature", "Tank Current temperature", "number", False),
    ]
