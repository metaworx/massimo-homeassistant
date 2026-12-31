"""Home Assistant entities for the heating-unit tests: registry entries of
a heater's integration with their states, and no platform behind them."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.massimo.units import CONF_ENTITIES, CONF_ENTITY, CONF_ROLE, CONF_WRITABLE

# The integration the heater's entities are of.
HEATER = "heater"


def heater_device(hass: HomeAssistant, name: str = "Boiler") -> dr.DeviceEntry:
    """A device of the heater's, with its config entry."""
    entry = next(iter(hass.config_entries.async_entries(HEATER)), None)
    if entry is None:
        entry = MockConfigEntry(domain=HEATER)
        entry.add_to_hass(hass)
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(HEATER, name.lower())}, name=name
    )


def entity(
    hass: HomeAssistant,
    domain: str,
    name: str,
    state: str | None,
    *,
    device: dr.DeviceEntry | None = None,
    attributes: dict[str, Any] | None = None,
    capabilities: dict[str, Any] | None = None,
    **registry: Any,
) -> er.RegistryEntry:
    """An entity in the registry, named, with a state where one is given."""
    entry = er.async_get(hass).async_get_or_create(
        domain,
        HEATER,
        name.lower().replace(" ", "_"),
        device_id=device.id if device else None,
        config_entry=hass.config_entries.async_get_entry(device.config_entry_id) if device else None,
        original_name=name,
        has_entity_name=True,
        capabilities=capabilities,
        **registry,
    )
    if state is not None:
        hass.states.async_set(entry.entity_id, state, attributes or {})
    return entry


def unit_data(*entries: er.RegistryEntry, roles: dict[str, str] | None = None, read_only: tuple[str, ...] = ()) -> dict:
    """A unit's subentry data of these entities; roles by registry id."""
    return {
        "kind": "heat_source",
        CONF_ENTITIES: [
            {CONF_ENTITY: e.id, CONF_ROLE: (roles or {}).get(e.id), CONF_WRITABLE: e.id not in read_only}
            for e in entries
        ],
    }


async def massimo_entry(hass: HomeAssistant, server: Any, key: str, subentries: tuple = ()) -> MockConfigEntry:
    """A Massimo entry of the server, set up, with the key given."""
    from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL

    from custom_components.massimo.const import DOMAIN

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=server.node_id or server.url,
        data={CONF_URL: server.url, CONF_API_KEY: key, CONF_VERIFY_SSL: True},
        subentries_data=subentries,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def unit_subentry(title: str, data: dict) -> dict:
    """A unit as a MockConfigEntry's subentries_data takes it."""
    return {"data": data, "subentry_type": "unit", "title": title, "unique_id": None}


async def eventually(hass: HomeAssistant, read: Any, holds: Any, seconds: float = 20) -> Any:
    """What read() returns once holds(it) does; read runs off the event
    loop, as the requests to the server do."""
    import asyncio

    deadline = hass.loop.time() + seconds
    while True:
        value = await hass.async_add_executor_job(read)
        if holds(value):
            return value
        if hass.loop.time() > deadline:
            raise AssertionError(f"not in {seconds} s; last: {value!r}")
        await asyncio.sleep(0.1)
