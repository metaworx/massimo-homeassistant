"""The Massimo integration: a Massimo server's MAX! Cubes in Home Assistant.

Massimo (https://github.com/metaworx/massimo) holds the Cubes; this
integration is one more client of its HTTP API, signed in with an API key
of the role ``integration``.
"""

from __future__ import annotations

from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import MassimoClient
from .const import DOMAIN
from .coordinator import MassimoConfigEntry, MassimoCoordinator
from .entity import register_cubes, server_id
from .frontend import async_register_frontend
from .services import async_register_services
from .unit_export import UnitExporter, async_remove_units

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's own services, once, whatever the
    entries."""
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MassimoConfigEntry) -> bool:
    """Read the server, then follow its Cubes' event streams.

    Returns True: Home Assistant 2026.10 requires a boolean, and 2026.11,
    which asks for None, ignores one from a custom integration.
    """
    session = async_get_clientsession(hass, verify_ssl=entry.data.get(CONF_VERIFY_SSL, True))
    client = MassimoClient(session, entry.data[CONF_URL], entry.data.get(CONF_API_KEY))
    coordinator = MassimoCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    register_cubes(coordinator)
    await async_register_frontend(hass)
    coordinator.start_streams()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.unit_exporter = UnitExporter(hass, entry, client)
    await coordinator.unit_exporter.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MassimoConfigEntry) -> bool:
    """Stop following the server; the entry's background tasks end with it.
    Its heating units are said to be unavailable in Massimo."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    if entry.runtime_data.unit_exporter is not None:
        await entry.runtime_data.unit_exporter.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: MassimoConfigEntry) -> None:
    """The entry is removed: its heating units are removed from Massimo."""
    session = async_get_clientsession(hass, verify_ssl=entry.data.get(CONF_VERIFY_SSL, True))
    await async_remove_units(hass, entry, MassimoClient(session, entry.data[CONF_URL], entry.data.get(CONF_API_KEY)))


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MassimoConfigEntry, device: dr.DeviceEntry
) -> bool:
    """A device may be removed by hand once the server no longer lists it;
    the server's own, never while its entry is set up."""
    kept = entry.runtime_data.data.serials() | {server_id(entry.runtime_data)}
    return not any(domain == DOMAIN and ident in kept for domain, ident in device.identifiers)
