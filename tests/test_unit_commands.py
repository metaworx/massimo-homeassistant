"""Massimo's commands to a heating unit, carried out in Home Assistant
and confirmed (custom_components/massimo/unit_export.py): set and run as
a user of Massimo's with units.control does, against a real Massimo."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from datetime import timedelta
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.massimo import unit_export
from custom_components.massimo.const import DOMAIN

from .conftest import Server, command, set_unit_field, units
from .units_common import entity, eventually, massimo_entry, unit_data, unit_subentry

MODES = ["standby", "heating"]
ENDED = ("acknowledged", "failed", "expired")


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A broken stream is opened again sooner than in use."""
    monkeypatch.setattr(unit_export, "RECONNECT_FIRST", timedelta(seconds=0.2))
    monkeypatch.setattr(unit_export, "RECONNECT_LAST", timedelta(seconds=1))
    yield


async def _unit(hass: HomeAssistant, server: Server, *entries: er.RegistryEntry) -> tuple[Any, dict]:
    """A Massimo entry with one unit of those entities, and the unit as
    Massimo has it once its values are there."""
    title = f"Boiler {secrets.token_hex(3)}"
    entry = await massimo_entry(hass, server, server.key, (unit_subentry(title, unit_data(*entries)),))
    read = lambda: next((u for u in units(server) if u["label"] == title), None)  # noqa: E731
    return entry, await eventually(hass, read, lambda u: u and u["available"] and u["values"])


async def _set(hass: HomeAssistant, server: Server, unit: dict, field: str, value: object) -> dict:
    """Set a field from Massimo and wait for the command's end."""
    sent = await hass.async_add_executor_job(set_unit_field, server, unit["id"], field, value)
    return await _ended(hass, server, sent)


async def _ended(hass: HomeAssistant, server: Server, sent: dict) -> dict:
    return await eventually(hass, lambda: command(server, sent["id"]), lambda c: c["state"] in ENDED)


async def test_helpers_are_set_from_massimo(hass: HomeAssistant, units_server: Server) -> None:
    """A select, a switch, a number and a text of Home Assistant's own
    helpers, each set from Massimo, seen in Home Assistant, and the new
    value back in Massimo."""
    assert await async_setup_component(hass, "input_select", {"input_select": {"mode": {"options": MODES}}})
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"boost": {}}})
    assert await async_setup_component(
        hass, "input_number", {"input_number": {"target": {"min": 5, "max": 30, "step": 0.5, "initial": 20}}}
    )
    assert await async_setup_component(hass, "input_text", {"input_text": {"note": {"initial": "none"}}})
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    mode, boost, target, note = (
        registry.async_get(entity_id)
        for entity_id in ("input_select.mode", "input_boolean.boost", "input_number.target", "input_text.note")
    )
    _, unit = await _unit(hass, units_server, mode, boost, target, note)

    for entry_, value, state in (
        (mode, "heating", "heating"),
        (boost, True, "on"),
        (boost, False, "off"),
        (target, 21.5, "21.5"),
        (note, "serviced", "serviced"),
    ):
        done = await _set(hass, units_server, unit, entry_.id, value)
        assert done["state"] == "acknowledged", done
        assert hass.states.get(entry_.entity_id).state == state
    read = lambda: next(u for u in units(units_server) if u["id"] == unit["id"])  # noqa: E731
    seen = await eventually(hass, read, lambda u: u["values"].get(note.id) == "serviced")
    assert seen["values"] == {mode.id: "heating", boost.id: False, target.id: 21.5, note.id: "serviced"}


async def test_each_entity_takes_its_own_service(hass: HomeAssistant, units_server: Server) -> None:
    """A select, a switch, a number, a date and a text entity are set
    with their domain's service, the entity named and the value as the
    service takes it."""
    mode = entity(hass, "select", "Mode", "standby", attributes={"options": MODES})
    pump = entity(hass, "switch", "Pump", "off")
    curve = entity(hass, "number", "Curve", "1.0", attributes={"min": 0, "max": 3, "step": 0.1})
    day = entity(hass, "date", "Holiday", "2026-01-01")
    name = entity(hass, "text", "Name", "old", attributes={"min": 0, "max": 20})
    _, unit = await _unit(hass, units_server, mode, pump, curve, day, name)
    # After the entry is set up: its platforms bring their domains' own
    # services, which these replace.
    calls = {
        (domain, service): async_mock_service(hass, domain, service)
        for domain, service in (
            ("select", "select_option"), ("switch", "turn_on"), ("switch", "turn_off"),
            ("number", "set_value"), ("date", "set_value"), ("text", "set_value"),
        )
    }  # fmt: skip

    for entry_, value, service, data in (
        (mode, "heating", "select_option", {"option": "heating"}),
        (pump, True, "turn_on", {}),
        (pump, False, "turn_off", {}),
        (curve, 1.4, "set_value", {"value": 1.4}),
        (day, "2026-02-14", "set_value", {"date": "2026-02-14"}),
        (name, "new", "set_value", {"value": "new"}),
    ):
        done = await _set(hass, units_server, unit, entry_.id, value)
        assert done["state"] == "acknowledged", done
        (call,) = calls[(entry_.domain, service)]
        assert call.data == data | {"entity_id": entry_.entity_id}
        assert call.context.user_id is None
        calls[(entry_.domain, service)].clear()


async def test_a_refusal_carries_its_reason(hass: HomeAssistant, units_server: Server) -> None:
    """A call that raises refuses the command with the error's text; an
    entity that is unavailable refuses it before any call."""
    mode = entity(hass, "select", "Mode", "standby", attributes={"options": MODES})
    pump = entity(hass, "switch", "Pump", "off")
    called = []

    async def locked(call: ServiceCall) -> None:
        called.append(call)
        raise HomeAssistantError("the boiler is locked")

    _, unit = await _unit(hass, units_server, mode, pump)
    hass.services.async_register("select", "select_option", locked)
    turned = async_mock_service(hass, "switch", "turn_on")

    done = await _set(hass, units_server, unit, mode.id, "heating")
    assert done["state"] == "failed" and "the boiler is locked" in str(done.get("result")) and called

    hass.states.async_set(pump.entity_id, "unavailable")
    done = await _set(hass, units_server, unit, pump.id, True)
    assert done["state"] == "failed" and unit_export.REFUSED_GONE in str(done.get("result"))
    assert not turned


async def test_a_units_commands_run_in_order(hass: HomeAssistant, units_server: Server) -> None:
    """Two commands to one unit: the second starts when the first has
    ended, while another unit's command runs beside them."""
    mode = entity(hass, "select", "Mode", "standby", attributes={"options": MODES})
    other = entity(hass, "select", "Other", "standby", attributes={"options": MODES})
    log: list[str] = []

    async def slow(call: ServiceCall) -> None:
        log.append(f"start {call.data['option']} {call.data['entity_id']}")
        await asyncio.sleep(1)
        log.append(f"end {call.data['option']} {call.data['entity_id']}")

    _, unit = await _unit(hass, units_server, mode)
    hass.services.async_register("select", "select_option", slow)
    title = f"Second {secrets.token_hex(3)}"
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(data=MappingProxyType(unit_data(other)), subentry_type="unit", title=title, unique_id=None),
    )
    second = await eventually(
        hass, lambda: next((u for u in units(units_server) if u["label"] == title), None), lambda u: u and u["values"]
    )

    sent = [
        await hass.async_add_executor_job(set_unit_field, units_server, unit["id"], mode.id, "heating"),
        await hass.async_add_executor_job(set_unit_field, units_server, unit["id"], mode.id, "standby"),
        await hass.async_add_executor_job(set_unit_field, units_server, second["id"], other.id, "heating"),
    ]
    for one in sent:
        assert (await _ended(hass, units_server, one))["state"] == "acknowledged"
    own = [line for line in log if line.endswith(mode.entity_id)]
    assert own == [f"{step} {value} {mode.entity_id}" for value in ("heating", "standby") for step in ("start", "end")]
    assert log.index(f"start heating {other.entity_id}") < log.index(f"start standby {mode.entity_id}")


async def test_a_command_made_while_the_stream_was_down(hass: HomeAssistant, units_server: Server) -> None:
    """A command made while the units' stream is broken is carried out
    when the stream is open again, if Massimo still waits for it. The
    stream is cut here and not by an unload, which would make the unit
    unavailable and Massimo refuse the command."""
    mode = entity(hass, "select", "Mode", "standby", attributes={"options": MODES})
    entry, unit = await _unit(hass, units_server, mode)
    calls = async_mock_service(hass, "select", "select_option")
    exporter = entry.runtime_data.unit_exporter

    exporter._tasks[0].cancel()
    await asyncio.gather(exporter._tasks[0], return_exceptions=True)
    exporter.connected = False
    sent = await hass.async_add_executor_job(set_unit_field, units_server, unit["id"], mode.id, "heating")
    await asyncio.sleep(1)
    assert not calls and (await hass.async_add_executor_job(command, units_server, sent["id"]))["state"] not in ENDED
    exporter._tasks[0] = entry.async_create_background_task(hass, exporter._follow(), "the units' stream again")

    assert (await _ended(hass, units_server, sent))["state"] == "acknowledged"
    assert [call.data["option"] for call in calls] == ["heating"]


async def test_unloading_refuses_what_waits_and_runs(hass: HomeAssistant, units_server: Server) -> None:
    """A command running and one waiting behind it when the entry is
    unloaded are refused at once, not left for Massimo to time out."""
    mode = entity(hass, "select", "Mode", "standby", attributes={"options": MODES})
    started = asyncio.Event()

    async def never(call: ServiceCall) -> None:
        started.set()
        await asyncio.sleep(3600)

    entry, unit = await _unit(hass, units_server, mode)
    hass.services.async_register("select", "select_option", never)
    sent = [
        await hass.async_add_executor_job(set_unit_field, units_server, unit["id"], mode.id, value)
        for value in ("heating", "standby")
    ]
    exporter = entry.runtime_data.unit_exporter
    async with asyncio.timeout(10):
        await started.wait()
        while not any(exporter._waiting.values()):
            await asyncio.sleep(0.05)

    assert await hass.config_entries.async_unload(entry.entry_id)
    for one in sent:
        done = await hass.async_add_executor_job(command, units_server, one["id"])
        assert done["state"] == "failed" and unit_export.REFUSED_STOPPED in str(done.get("result"))
