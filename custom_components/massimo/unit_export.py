"""The exporter: the entry's heating units kept at Massimo.

Each unit of the entry (a subentry, units.py) is put to Massimo as its
description and kept current by state patches, as its source (Massimo's
docs/api-v1.md, "Units").

- **Whether it runs:** Massimo lists the feature ``units`` (Massimo 0.23)
  and the entry's key is a registered integration's; Massimo takes a unit
  from no other. Otherwise nothing is sent, a repair says which is missing,
  and the server's health is read again every five minutes, so that an
  updated server is taken up without a reload.
- **The stream** of the units is opened first, with the integration's own
  key, since the commands to the units come on it. After every connection
  each description is put, which changes nothing where it is the same, and
  then the unit's whole state: that is what Massimo asks of a source after
  a reconnection or a re-enable.
- **State changes** are gathered: one patch a second per unit at most, of
  the values that changed, one request at a time. A value is one of the
  description last put; a patch Massimo refuses puts the description and
  sends the whole state.
- **The description** is built again five seconds after a unit's entities
  changed in the registry or in what they offer, and at once when its
  subentry changed, without reloading the entry; it is put only where it
  differs from the one last put.
- **A unit removed** is deleted at Massimo; a delete that fails is kept
  and tried again. The keys put are kept in Home Assistant's storage,
  since Massimo shows a source none of its own units.
- **When Home Assistant stops or the entry is unloaded** every unit is
  said to be unavailable, as far as five seconds allow. A crash says
  nothing, and Massimo then goes on showing the unit as it was.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .api import (
    MassimoAuthError,
    MassimoClient,
    MassimoConnectionError,
    MassimoError,
    MassimoNotFoundError,
    MassimoRefusedError,
    StreamEvent,
)
from .const import DOMAIN, LOGGER, RECONNECT_FIRST, RECONNECT_LAST
from .units import EMPTY, SUBENTRY_UNIT, Unit, async_translations, build, source_key

# The repairs: what keeps every unit from Massimo, and what keeps one.
ISSUE_MASSIMO = "units_need_massimo"
ISSUE_REGISTRATION = "units_need_registration"
ISSUE_EMPTY = "unit_empty"
ISSUE_TOO_LARGE = "unit_too_large"
ISSUE_LIMIT = "unit_limit"
ISSUE_REFUSED = "unit_refused"
UNIT_ISSUES = (ISSUE_EMPTY, ISSUE_TOO_LARGE, ISSUE_LIMIT, ISSUE_REFUSED)

# A unit's patches are at least this far apart.
PATCH_EVERY = timedelta(seconds=1)
# A description is built again this long after its entities last changed.
REBUILD_AFTER = timedelta(seconds=5)
# A server without units is asked again this often.
HEALTH_EVERY = timedelta(minutes=5)
# What saying "unavailable" may take at a stop.
STOP_WITHIN = 5

# What of an entity's attributes is in a description.
DESCRIBED = ("options", "min", "max", "step", "unit_of_measurement", "device_class", "friendly_name")


def storage_key(entry_id: str) -> str:
    """Where an entry's unit keys are kept."""
    return f"{DOMAIN}.units.{entry_id}"


def _text(description: dict[str, Any]) -> str:
    """A description as one text, to tell a changed one."""
    return json.dumps(description, sort_keys=True, ensure_ascii=False)


class UnitExporter:
    """Keeps an entry's heating units at Massimo."""

    def __init__(self, hass: HomeAssistant, entry: Any, client: MassimoClient) -> None:
        """Initialise the exporter; ``async_start`` begins its work."""
        self.hass = hass
        self.entry = entry
        self.client = client
        self.units: dict[str, Unit] = {}
        self.last_error: str | None = None
        # Whether the units' stream is open: nothing is sent without.
        self.connected = False
        self._store: Store[dict[str, Any]] = Store(hass, 1, storage_key(entry.entry_id))
        # The unit ids Massimo answered, by source key, and the keys to
        # delete there: kept in storage.
        self._ids: dict[str, str] = {}
        self._deletes: set[str] = set()
        # By source key: the description last put, the values and the
        # availability last sent, and when.
        self._put: dict[str, str] = {}
        self._sent: dict[str, dict[str, Any]] = {}
        self._available: dict[str, bool] = {}
        self._sent_at: dict[str, float] = {}
        # What is to do, by source key: put the description, send the
        # whole state, send what changed. A blocked unit waits for a
        # change of its description.
        self._describe: set[str] = set()
        self._whole: set[str] = set()
        self._changed: set[str] = set()
        self._blocked: dict[str, str] = {}
        self._wake = asyncio.Event()
        self._wanted = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._unsub: list[CALLBACK_TYPE] = []
        self._unsub_states: CALLBACK_TYPE | None = None
        self._unsub_rebuild: CALLBACK_TYPE | None = None
        self._unsub_later: CALLBACK_TYPE | None = None
        self._subentries: str = ""
        self._stopped = False

    # -- starting and stopping -------------------------------------------

    async def async_start(self) -> None:
        """Read what was kept, build the units, and begin."""
        kept = await self._store.async_load() or {}
        self._ids = dict(kept.get("ids") or {})
        self._deletes = set(kept.get("deletes") or [])
        await self._rebuild()
        self._unsub = [
            self.entry.add_update_listener(self._entry_updated),
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated),
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_updated),
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._hass_stopping),
        ]
        for job, name in ((self._follow(), "units' stream"), (self._work(), "units")):
            self._tasks.append(self.entry.async_create_background_task(self.hass, job, f"{DOMAIN} {name}"))

    async def async_stop(self) -> None:
        """End the work and say every unit is unavailable."""
        if self._stopped:
            return
        self._stopped = True
        for unsub in (*self._unsub, self._unsub_states, self._unsub_rebuild, self._unsub_later):
            if unsub:
                unsub()
        self._unsub = []
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._say_unavailable()

    async def _hass_stopping(self, event: Event) -> None:
        await self._say_unavailable()

    async def _say_unavailable(self) -> None:
        """Every unit Massimo has of this entry is unavailable from now,
        as far as the time allows."""
        keys = [key for key in self.units if key in self._put and self._available.get(key, True)]
        if not keys or not self.connected:
            return
        self.connected = False

        async def say(key: str) -> None:
            try:
                await self.client.patch_unit_state(key, available=False)
            except MassimoError as err:
                LOGGER.debug("the unit %s could not be said unavailable: %s", key, err)

        try:
            async with asyncio.timeout(STOP_WITHIN):
                await asyncio.gather(*(say(key) for key in keys))
        except TimeoutError:
            LOGGER.debug("not every unit could be said unavailable in time")

    # -- what Massimo can take --------------------------------------------

    @property
    def _coordinator(self) -> Any:
        return self.entry.runtime_data

    def _needs(self) -> str | None:
        """The repair that says why no unit is sent, or None."""
        coordinator = self._coordinator
        if not coordinator.data.feature("units"):
            return ISSUE_MASSIMO
        if coordinator.integration is None:
            return ISSUE_REGISTRATION
        return None

    @callback
    def _issue(self, name: str, holds: bool, key: str = "", **placeholders: str) -> None:
        """Raise a repair of the entry's units, or of one unit, or remove
        it."""
        issue_id = f"{name}_{self.entry.entry_id}{'_' + key if key else ''}"
        if not holds:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=name,
            translation_placeholders={"title": self.entry.title, "url": self.client.url} | placeholders,
        )

    @callback
    def _block(self, key: str, issue: str | None, error: str = "") -> None:
        """A unit Massimo does not take, with the repair that says why;
        None takes the block and its repairs away."""
        for name in UNIT_ISSUES:
            self._issue(name, name == issue, key, unit=self.units[key].title if key in self.units else key, error=error)
        if issue:
            self._blocked[key] = issue
        else:
            self._blocked.pop(key, None)

    # -- the units as they are now ----------------------------------------

    async def _entry_updated(self, hass: HomeAssistant, entry: Any) -> None:
        """The entry changed: a unit added, changed or removed is taken up
        at once, without a reload."""
        if self._subentries != self._subentries_text():
            await self._rebuild()

    def _subentries_text(self) -> str:
        return json.dumps(
            {
                sub.subentry_id: [sub.title, dict(sub.data)]
                for sub in self.entry.subentries.values()
                if sub.subentry_type == SUBENTRY_UNIT
            },
            sort_keys=True,
            default=str,
        )

    @callback
    def _registry_updated(self, event: Event) -> None:
        """An entity or a device changed in its registry: a name, an id."""
        self._rebuild_soon()

    @callback
    def _rebuild_soon(self) -> None:
        if self._unsub_rebuild:
            self._unsub_rebuild()

        async def rebuild(now: Any) -> None:
            self._unsub_rebuild = None
            await self._rebuild()

        self._unsub_rebuild = async_call_later(self.hass, REBUILD_AFTER, rebuild)

    async def _rebuild(self) -> None:
        """Build every unit from its subentry as the entities are now; a
        description that differs from the one last put is put again, and a
        unit without a subentry is deleted."""
        self._subentries = self._subentries_text()
        units: dict[str, Unit] = {}
        for sub in list(self.entry.subentries.values()):
            if sub.subentry_type != SUBENTRY_UNIT:
                continue
            key = source_key(sub.subentry_id)
            texts = await async_translations(self.hass, sub.data)
            units[key] = build(self.hass, key, sub.title, sub.data, texts, self.units.get(key))
        self.units = units
        gone = (set(self._ids) | set(self._put)) - set(units)
        if gone:
            self._deletes |= gone
            for key in gone:
                self._forget(key)
                self._block(key, None)
            self._save()
        for key, unit in units.items():
            if _text(unit.description) != self._put.get(key):
                self._describe.add(key)
                self._block(key, None)
        self._follow_states()
        self._wanted.set()
        self._wake.set()

    def _forget(self, key: str) -> None:
        """Drop what is known of a unit that is no longer one."""
        self._ids.pop(key, None)
        for per_unit in (self._put, self._sent, self._available, self._sent_at):
            per_unit.pop(key, None)
        for todo in (self._describe, self._whole, self._changed):
            todo.discard(key)

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"ids": self._ids, "deletes": sorted(self._deletes)}, 1)

    @callback
    def _follow_states(self) -> None:
        """Follow the states of every unit's entities."""
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        entity_ids = set().union(*(unit.entity_ids for unit in self.units.values())) if self.units else set()
        if entity_ids:
            self._unsub_states = async_track_state_change_event(self.hass, sorted(entity_ids), self._state_changed)

    @callback
    def _state_changed(self, event: Event) -> None:
        """An entity changed: its units have something to send, and where
        what it offers changed, a description to build again."""
        entity_id = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        for key, unit in self.units.items():
            if entity_id in unit.entity_ids:
                self._changed.add(key)
        # An unavailable entity has lost its attributes, not changed them.
        there = [state for state in (old, new) if state is not None and state.state != STATE_UNAVAILABLE]
        described = [[state.attributes.get(name) for name in DESCRIBED] for state in there]
        if len(there) == 2 and described[0] != described[1]:
            self._rebuild_soon()
        self._wake.set()

    # -- the stream --------------------------------------------------------

    async def _follow(self) -> None:
        """Hold the units' stream open while there is a unit to keep, or
        a delete to send."""
        wait = RECONNECT_FIRST.total_seconds()
        while True:
            if not self.units and not self._deletes:
                self._wanted.clear()
                await self._wanted.wait()
                continue
            needs = self._needs()
            self._issue(ISSUE_MASSIMO, needs == ISSUE_MASSIMO and bool(self.units))
            self._issue(ISSUE_REGISTRATION, needs == ISSUE_REGISTRATION and bool(self.units))
            if needs == ISSUE_REGISTRATION:
                # Only a reconfigured entry registers, and that reloads it.
                self._wanted.clear()
                await self._wanted.wait()
                continue
            if needs == ISSUE_MASSIMO:
                await asyncio.sleep(HEALTH_EVERY.total_seconds())
                await self._read_health()
                continue
            try:
                async for event in self.client.unit_events():
                    if event.kind != "open":
                        wait = RECONNECT_FIRST.total_seconds()
                    self._event(event)
                LOGGER.debug("the units' stream ended")
            except MassimoRefusedError as err:
                # The integration disabled, or another installation
                # accepted: waited out, since the owner may undo either.
                LOGGER.debug("the units' stream is refused: %s", err)
                self.last_error = str(err)
            except MassimoAuthError as err:
                self.last_error = str(err)
                self.connected = False
                self.entry.async_start_reauth(self.hass)
                return
            except MassimoError as err:
                LOGGER.debug("the units' stream broke: %s", err)
                self.last_error = str(err)
            self.connected = False
            await asyncio.sleep(wait)
            wait = min(wait * 2, RECONNECT_LAST.total_seconds())

    async def _read_health(self) -> None:
        """Ask the server again what it can do."""
        try:
            server = await self.client.health()
        except MassimoError as err:
            LOGGER.debug("the server's health could not be read: %s", err)
            return
        self._coordinator.data.server = server

    @callback
    def _event(self, event: StreamEvent) -> None:
        """Take an event of the units' stream."""
        if event.kind == "open":
            # Massimo asks a source for its descriptions and its whole
            # state after every connection.
            self.connected = True
            self._describe |= set(self.units)
            self._wake.set()
        elif event.kind == "unit_command":
            self._command(event.data)

    @callback
    def _command(self, data: Mapping[str, Any]) -> None:
        """A command to one of the units."""

    @callback
    def cut_stream(self) -> None:
        """End the stream as a broken connection would, for a test: it is
        opened again as after any break."""
        self.connected = False
        self._tasks[0].cancel()
        self._tasks[0] = self.entry.async_create_background_task(self.hass, self._follow(), f"{DOMAIN} units' stream")

    # -- the work ----------------------------------------------------------

    async def _work(self) -> None:
        """Send what is to do, one request at a time; what fails for the
        connection's sake is tried again."""
        wait = RECONNECT_FIRST.total_seconds()
        while True:
            await self._wake.wait()
            self._wake.clear()
            if not self.connected:
                continue
            try:
                await self._send_all()
                wait = RECONNECT_FIRST.total_seconds()
            except MassimoRefusedError as err:
                self.last_error = str(err)
                if err.code == "unit_source_only":
                    self._issue(ISSUE_REGISTRATION, True)
                    continue
                await self._again(wait)
                wait = min(wait * 2, RECONNECT_LAST.total_seconds())
            except MassimoAuthError as err:
                self.last_error = str(err)
                self.entry.async_start_reauth(self.hass)
                return
            except MassimoError as err:
                LOGGER.debug("the units could not be sent: %s", err)
                self.last_error = str(err)
                await self._again(wait)
                wait = min(wait * 2, RECONNECT_LAST.total_seconds())

    async def _again(self, wait: float) -> None:
        """After a failure: everything again, with the whole state."""
        self._whole |= set(self._put) & set(self.units)
        await asyncio.sleep(wait)
        self._wake.set()

    async def _send_all(self) -> None:
        for key in sorted(self._deletes):
            await self._delete(key)
        for key in list(self.units):
            if key in self.units and key not in self._blocked:
                await self._send(key)

    async def _delete(self, key: str) -> None:
        try:
            await self.client.delete_unit(key)
        except MassimoNotFoundError:
            pass  # gone already
        self._deletes.discard(key)
        self._save()

    async def _send(self, key: str) -> None:
        """Bring one unit up to date at Massimo."""
        unit = self.units[key]
        if key in self._describe:
            if not await self._describe_unit(unit):
                return
        if key in self._whole:
            await self._patch(unit, whole=True)
        elif key in self._changed:
            due = self._sent_at.get(key, 0) + PATCH_EVERY.total_seconds() - self.hass.loop.time()
            if due > 0:
                self._wake_in(due)
                return
            await self._patch(unit, whole=False)

    def _wake_in(self, seconds: float) -> None:
        """Look again once a unit's next patch is due."""
        if self._unsub_later is None:

            @callback
            def wake(now: Any) -> None:
                self._unsub_later = None
                self._wake.set()

            self._unsub_later = async_call_later(self.hass, seconds, wake)

    async def _describe_unit(self, unit: Unit) -> bool:
        """Put a unit's description; False where Massimo does not take
        it, which a repair then says."""
        key = unit.key
        if unit.problem:
            self._describe.discard(key)
            self._block(key, ISSUE_EMPTY if unit.problem == EMPTY else ISSUE_TOO_LARGE)
            if key in self._put:
                # What Massimo has is no longer the unit: taken away.
                self._deletes.add(key)
                self._forget(key)
                self._save()
                self._wake.set()
            return False
        try:
            answer = await self.client.put_unit(key, unit.description)
        except MassimoRefusedError, MassimoConnectionError:
            raise
        except MassimoError as err:
            if isinstance(err, MassimoAuthError):
                raise
            self._describe.discard(key)
            self._block(key, ISSUE_LIMIT if err.code == "unit_limit" else ISSUE_REFUSED, str(err))
            self.last_error = str(err)
            return False
        self._describe.discard(key)
        self._put[key] = _text(unit.description)
        self._whole.add(key)
        if self._ids.get(key) != answer.get("id"):
            self._ids[key] = answer.get("id")
            self._save()
        return True

    async def _patch(self, unit: Unit, whole: bool) -> None:
        """Send a unit's state: all of it, or what changed since the last
        patch. A patch Massimo refuses for a value, or for a unit it does
        not have, puts the description and sends the whole state once."""
        key = unit.key
        values = unit.values(self.hass)
        available = unit.available(self.hass)
        sent = {} if whole else self._sent.get(key, {})
        changed = {name: value for name, value in values.items() if sent.get(name, self) != value}
        self._changed.discard(key)
        self._whole.discard(key)
        if not whole and not changed and self._available.get(key) == available:
            return
        try:
            await self.client.patch_unit_state(
                key, changed, available if whole or self._available.get(key) != available else None
            )
        except MassimoRefusedError, MassimoAuthError, MassimoConnectionError:
            self._whole.add(key)
            raise
        except MassimoError as err:
            self.last_error = str(err)
            if whole and not isinstance(err, MassimoNotFoundError):
                # The whole state right after its description: nothing
                # more to try until something changes.
                LOGGER.warning("Massimo refused the state of the unit %s: %s", unit.title, err)
                return
            self._describe.add(key)
            self._wake.set()
            return
        self._sent[key] = (sent | changed) if not whole else dict(values)
        self._available[key] = available
        self._sent_at[key] = self.hass.loop.time()

    # -- for the diagnostics ----------------------------------------------

    def diagnostics(self) -> dict[str, Any]:
        """What the exporter knows, without an entity's name or state."""
        return {
            "connected": self.connected,
            "needs": self._needs(),
            "last_error": self.last_error,
            "deletes": len(self._deletes),
            "units": [
                {
                    "key": key,
                    "id": self._ids.get(key),
                    "fields": len(unit.parts),
                    "actions": len(unit.actions),
                    "problem": unit.problem,
                    "blocked": self._blocked.get(key),
                    "notes": len(unit.notes),
                }
                for key, unit in self.units.items()
            ],
        }


async def async_remove_units(hass: HomeAssistant, entry: Any, client: MassimoClient) -> None:
    """A removed entry's units deleted at Massimo, once, and what was kept
    of them removed: a unit whose delete Massimo did not take stays there
    until the integration is removed in Massimo."""
    store: Store[dict[str, Any]] = Store(hass, 1, storage_key(entry.entry_id))
    kept = await store.async_load() or {}
    keys = set(kept.get("ids") or {}) | set(kept.get("deletes") or [])
    keys |= {source_key(sub.subentry_id) for sub in entry.subentries.values() if sub.subentry_type == SUBENTRY_UNIT}
    for key in sorted(keys):
        try:
            await client.delete_unit(key)
        except MassimoNotFoundError:
            pass
        except MassimoError as err:
            LOGGER.warning(
                "The heating unit %s could not be removed from Massimo at %s and stays there: %s", key, client.url, err
            )
    await store.async_remove()
