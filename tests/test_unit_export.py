"""The exporter: an entry's heating units kept at a real Massimo
(custom_components/massimo/unit_export.py), read back as the owner."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from datetime import timedelta
from types import MappingProxyType

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.massimo import unit_export
from custom_components.massimo.const import DOMAIN

from .conftest import Server, has_units, http, owner_http, units
from .units_common import entity, eventually, heater_device, massimo_entry, unit_data, unit_subentry

MODES = ["standby", "heating"]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A description is built again, and a broken stream opened again,
    sooner than in use."""
    monkeypatch.setattr(unit_export, "REBUILD_AFTER", timedelta(seconds=0.2))
    monkeypatch.setattr(unit_export, "RECONNECT_FIRST", timedelta(seconds=0.2))
    monkeypatch.setattr(unit_export, "RECONNECT_LAST", timedelta(seconds=1))
    yield


def _title() -> str:
    """A unit's name no other test has."""
    return f"Boiler {secrets.token_hex(3)}"


def _named(server: Server, title: str):
    """Reads the unit of that name as the owner, or None."""
    return lambda: next((u for u in units(server) if u["label"] == title), None)


def _issues(hass: HomeAssistant) -> set[str]:
    return {issue_id.split("_" + "0")[0] for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN}


async def test_a_unit_is_kept_at_massimo(hass: HomeAssistant, units_server: Server) -> None:
    """A unit of the entry appears in Massimo with its fields and values;
    a state change arrives, many at once as few patches; an entity that
    offers a new option brings its description first; a unit whose
    entities are all unavailable is unavailable."""
    boiler = heater_device(hass)
    mode = entity(hass, "select", "Mode", "heating", device=boiler, attributes={"options": MODES})
    flow = entity(hass, "sensor", "Flow", "60", device=boiler, attributes={"unit_of_measurement": "°C"})
    title = _title()
    entry = await massimo_entry(
        hass, units_server, units_server.key, (unit_subentry(title, unit_data(mode, flow, roles={mode.id: "mode"})),)
    )
    exporter = entry.runtime_data.unit_exporter
    read = _named(units_server, title)

    seen = await eventually(hass, read, lambda u: u and u["values"].get(flow.id) == 60)
    assert seen["available"] is True and seen["values"] == {mode.id: "heating", flow.id: 60}
    assert [g["label"] for g in seen["groups"]] == ["Boiler"]
    assert {f["key"]: (f["type"], f["writable"]) for f in seen["fields"]} == {
        mode.id: ("enum", True),
        flow.id: ("number", False),
    }
    assert next(f for f in seen["fields"] if f["key"] == mode.id)["role"] == "mode"
    assert _issues(hass) == set()

    patches = 0
    patch = exporter.client.patch_unit_state

    async def counted(*args: object, **kwargs: object) -> object:
        nonlocal patches
        patches += 1
        return await patch(*args, **kwargs)

    exporter.client.patch_unit_state = counted  # type: ignore[method-assign]
    for value in range(61, 81):
        hass.states.async_set(flow.entity_id, str(value), {"unit_of_measurement": "°C"})
    await eventually(hass, read, lambda u: u["values"].get(flow.id) == 80)
    assert patches <= 2, "twenty changes at once are one patch, or two"

    # A new option: its value is no option of the description Massimo has,
    # so the description goes first.
    hass.states.async_set(mode.entity_id, "party", {"options": [*MODES, "party"]})
    seen = await eventually(hass, read, lambda u: u["values"].get(mode.id) == "party")
    assert [o["value"] for o in next(f for f in seen["fields"] if f["key"] == mode.id)["options"]] == [*MODES, "party"]

    for entry_ in (mode, flow):
        hass.states.async_set(entry_.entity_id, "unavailable")
    seen = await eventually(hass, read, lambda u: u["available"] is False and not u["values"])
    assert {f["key"]: f["type"] for f in seen["fields"]} == {mode.id: "enum", flow.id: "number"}, "the fields stay"
    hass.states.async_set(flow.entity_id, "55", {"unit_of_measurement": "°C"})
    await eventually(hass, read, lambda u: u["available"] is True and u["values"].get(flow.id) == 55)

    diagnostics = exporter.diagnostics()
    assert diagnostics["connected"] and diagnostics["units"][0]["id"] == seen["id"]
    assert diagnostics["units"][0]["fields"] == 2


async def test_a_unit_added_changed_and_removed(hass: HomeAssistant, units_server: Server) -> None:
    """A subentry added while the entry is loaded becomes a unit without
    a reload, a changed one stays the same unit under its new name, and a
    removed one is removed from Massimo."""
    entry = await massimo_entry(hass, units_server, units_server.key)
    coordinator = entry.runtime_data
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    back = entity(hass, "sensor", "Return", "40", attributes={"unit_of_measurement": "°C"})
    title, renamed = _title(), _title()

    subentry = ConfigSubentry(data=MappingProxyType(unit_data(flow)), subentry_type="unit", title=title, unique_id=None)
    hass.config_entries.async_add_subentry(entry, subentry)
    first = await eventually(hass, _named(units_server, title), lambda u: u and u["values"] == {flow.id: 60})

    hass.config_entries.async_update_subentry(entry, subentry, title=renamed, data=unit_data(flow, back))
    seen = await eventually(hass, _named(units_server, renamed), lambda u: u and len(u["values"]) == 2)
    assert seen["id"] == first["id"] and seen["values"] == {flow.id: 60, back.id: 40}
    assert await hass.async_add_executor_job(_named(units_server, title)) is None

    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await eventually(hass, _named(units_server, renamed), lambda u: u is None)
    assert entry.runtime_data is coordinator, "the entry was not reloaded"


async def test_unloaded_is_unavailable_and_removed_is_gone(hass: HomeAssistant, units_server: Server) -> None:
    """Unloading the entry says its units are unavailable; setting it up
    again says they are back; removing the entry removes them."""
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    title = _title()
    entry = await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, unit_data(flow)),))
    read = _named(units_server, title)
    first = await eventually(hass, read, lambda u: u and u["available"] and u["values"])

    assert await hass.config_entries.async_unload(entry.entry_id)
    await eventually(hass, read, lambda u: u["available"] is False)

    assert await hass.config_entries.async_setup(entry.entry_id)
    seen = await eventually(hass, read, lambda u: u["available"] is True)
    assert seen["id"] == first["id"]

    assert await hass.config_entries.async_remove(entry.entry_id)
    await eventually(hass, read, lambda u: u is None)


async def test_a_delete_that_failed_is_sent_again(hass: HomeAssistant, units_server: Server) -> None:
    """While the owner has the integration disabled Massimo takes no
    delete; the key is kept, and the unit removed once the integration is
    enabled again."""
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    title = _title()
    entry = await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, unit_data(flow)),))
    exporter = entry.runtime_data.unit_exporter
    read = _named(units_server, title)
    await eventually(hass, read, lambda u: u and u["values"])
    (subentry,) = entry.subentries.values()
    integration = f"{units_server.url}/api/v1/integrations/{units_server.integration}"

    await hass.async_add_executor_job(http, "PUT", integration, units_server.owner, {"state": "disabled"})
    try:
        await eventually(hass, read, lambda u: u["available"] is False)
        hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
        await eventually(hass, lambda: exporter.diagnostics()["deletes"], lambda n: n == 1)
        assert await hass.async_add_executor_job(read) is not None
    finally:
        await hass.async_add_executor_job(owner_http, "PUT", integration, units_server.owner, {"state": "active"})
    await eventually(hass, read, lambda u: u is None)
    assert exporter.diagnostics()["deletes"] == 0


async def test_a_key_typed_by_hand_sends_nothing(hass: HomeAssistant, units_server: Server) -> None:
    """Massimo takes a unit from a registered integration's key alone: a
    repair says so, and no stream is opened."""
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    title = _title()
    entry = await massimo_entry(hass, units_server, units_server.typed_key, (unit_subentry(title, unit_data(flow)),))
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"units_need_registration_{entry.entry_id}")
    assert issue is not None and not entry.runtime_data.unit_exporter.connected
    assert await hass.async_add_executor_job(_named(units_server, title)) is None


async def test_a_massimo_without_units_sends_nothing(
    hass: HomeAssistant, massimo_server: Server, socket_enabled: None
) -> None:
    """Before Massimo 0.23 a repair says that heating units need a newer
    Massimo, and nothing is sent. Tested where the tests' Massimo has no
    units, until every channel has them."""
    if has_units(massimo_server):
        pytest.skip("this Massimo has heating units")
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    entry = await massimo_entry(hass, massimo_server, massimo_server.key, (unit_subentry(_title(), unit_data(flow)),))
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"units_need_massimo_{entry.entry_id}")
    assert issue is not None and not entry.runtime_data.unit_exporter.connected


async def test_a_lost_value_is_taken_back(hass: HomeAssistant, units_server: Server) -> None:
    """An entity that turns unknown has no value: Massimo's is taken
    back, while the unit stays available and the other value stays."""
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    back = entity(hass, "sensor", "Return", "40", attributes={"unit_of_measurement": "°C"})
    title = _title()
    await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, unit_data(flow, back)),))
    read = _named(units_server, title)
    await eventually(hass, read, lambda u: u and len(u["values"]) == 2)

    hass.states.async_set(flow.entity_id, "unknown", {"unit_of_measurement": "°C"})
    seen = await eventually(hass, read, lambda u: flow.id not in u["values"])
    assert seen["values"] == {back.id: 40} and seen["available"] is True
    hass.states.async_set(flow.entity_id, "61", {"unit_of_measurement": "°C"})
    await eventually(hass, read, lambda u: u["values"] == {flow.id: 61, back.id: 40})


async def test_the_source_stays_connected_and_removes_strays(
    hass: HomeAssistant, units_server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign of life goes to Massimo while the stream is open, and the
    unit is connected there. A unit Massimo has of this entry's key that
    is none here is removed after the next connection."""
    monkeypatch.setattr(unit_export, "SIGN_EVERY", timedelta(seconds=0.3))
    flow = entity(hass, "sensor", "Flow", "60", attributes={"unit_of_measurement": "°C"})
    title = _title()
    entry = await massimo_entry(hass, units_server, units_server.key, (unit_subentry(title, unit_data(flow)),))
    exporter = entry.runtime_data.unit_exporter
    read = _named(units_server, title)
    seen = await eventually(hass, read, lambda u: u and u["values"])
    assert seen["connected"] is True

    signs = 0
    listed = exporter.client.unit_source_keys

    async def counted() -> list[str]:
        nonlocal signs
        signs += 1
        return await listed()

    exporter.client.unit_source_keys = counted  # type: ignore[method-assign]
    await eventually(hass, lambda: signs, lambda n: n >= 2)
    assert (await hass.async_add_executor_job(read))["connected"] is True

    stray = f"stray-{secrets.token_hex(3)}"
    await exporter.client.put_unit(
        stray, {"kind": "heat_source", "lang": "en", "labels": {"en": stray}, "fields": [{"key": "x", "type": "text"}]}
    )
    assert await hass.async_add_executor_job(_named(units_server, stray)) is not None
    # The stream breaks and is opened again, as after any loss of it.
    exporter._tasks[0].cancel()
    exporter.connected = False
    exporter._tasks[0] = entry.async_create_background_task(hass, exporter._follow(), "the units' stream again")
    await eventually(hass, _named(units_server, stray), lambda u: u is None)
    assert await hass.async_add_executor_job(read) is not None
