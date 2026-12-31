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
  sends the whole state. A field that has lost its value, its entity
  unknown or out of reach, takes it back in Massimo; the whole state
  names every field, so that nothing stale is left.
- **A sign of life** every 45 seconds while the stream is open: Massimo
  shows a unit as connected, and takes commands to it, only while its
  source's stream is open and a request of its key came within the last
  90 seconds. The request reads the source's own unit keys.
- **The keys Massimo lists** after each connection that are no unit of
  the entry are deleted there: a unit whose removal Massimo never
  learned of.
- **The description** is built again five seconds after a unit's entities
  changed in the registry or in what they offer, and at once when its
  subentry changed, without reloading the entry; it is put only where it
  differs from the one last put.
- **A unit removed** is deleted at Massimo; a delete that fails is kept
  and tried again. The keys put are kept in Home Assistant's storage,
  since Massimo shows a source none of its own units.
- **A command** of Massimo's to a unit comes on the stream: a field to
  set, or an action to run. A unit's commands start one after another,
  in the order they came, each once the one before has ended or its time
  at Massimo is over; units run beside each other. The entity's service
  is called, and its return confirms the command; an entity that is gone
  or unavailable, and any error of the call, refuses it with the reason.
  A call that takes longer than Massimo waits goes on, and is confirmed
  late, which Massimo no longer takes.
- **When Home Assistant stops or the entry is unloaded** the commands
  waiting or running are refused, and every unit is said to be
  unavailable, as far as five seconds allow. A crash says nothing, and
  Massimo then goes on showing the unit as it was.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.const import (
    EVENT_HOMEASSISTANT_STOP,
    EVENT_SERVICE_REGISTERED,
    EVENT_SERVICE_REMOVED,
    STATE_UNAVAILABLE,
)
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, callback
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
from .units import (
    EMPTY,
    SUBENTRY_UNIT,
    Call,
    Unit,
    action_services,
    async_services,
    async_translations,
    build,
    cut,
    source_key,
)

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

# A sign of life is sent this often: Massimo wants one every 60 seconds.
SIGN_EVERY = timedelta(seconds=45)
# A confirmation that does not reach Massimo is sent again this long.
CONFIRM_FOR = timedelta(minutes=5)

# Why a command is refused, as Massimo's users read it.
REFUSED_UNIT = "Home Assistant has no such heating unit"
REFUSED_ITEM = "The heating unit has no such field or action in Home Assistant"
REFUSED_READ_ONLY = "The field cannot be set from Massimo"
REFUSED_GONE = "The entity is not available in Home Assistant"
REFUSED_STOPPED = "Home Assistant stopped"

# What of an entity's attributes is in a description.
DESCRIBED = (
    "options",
    "min",
    "max",
    "step",
    "unit_of_measurement",
    "device_class",
    "friendly_name",
    "supported_features",
    "hvac_modes",
    "preset_modes",
    "operation_list",
    "min_temp",
    "max_temp",
    "target_temp_step",
)
# An attribute that is a field once the entity has it.
APPEARING = "hvac_action"


def storage_key(entry_id: str) -> str:
    """Where an entry's unit keys are kept."""
    return f"{DOMAIN}.units.{entry_id}"


def _text(description: dict[str, Any]) -> str:
    """A description as one text, to tell a changed one."""
    return json.dumps(description, sort_keys=True, ensure_ascii=False)


@dataclass(slots=True, eq=False)
class Command:
    """A command of Massimo's to a unit: what to set or run, until when
    Massimo waits for it, and whether its outcome has been told."""

    id: str
    unit: str
    key: str
    item: str
    value: Any
    params: dict[str, Any]
    deadline: float
    told: bool = False
    call: asyncio.Task[None] | None = field(default=None, repr=False)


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
        # After a connection: Massimo's list of the entry's units is read,
        # and what is no unit here deleted there.
        self._reconcile = False
        # The services the units' actions call: one that comes, goes or
        # is described anew changes a description.
        self._services: set[str] = set()
        # The commands of each unit that wait their turn, the task that
        # starts them, and those begun and not yet told.
        self._waiting: dict[str, deque[Command]] = {}
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._begun: set[Command] = set()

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
            self.hass.bus.async_listen(EVENT_SERVICE_REGISTERED, self._service_changed),
            self.hass.bus.async_listen(EVENT_SERVICE_REMOVED, self._service_changed),
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._hass_stopping),
        ]
        for job, name in (
            (self._follow(), "units' stream"),
            (self._work(), "units"),
            (self._sign(), "units' sign of life"),
        ):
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
        await self._refuse_commands()
        await self._say_unavailable()

    async def _hass_stopping(self, event: Event) -> None:
        await self._refuse_commands()
        await self._say_unavailable()

    async def _refuse_commands(self) -> None:
        """Refuse the commands waiting or running, so that none is left
        for Massimo to time out; a running call is ended."""
        runners = list(self._runners.values())
        commands = [c for queue in self._waiting.values() for c in queue] + list(self._begun)
        calls = [c.call for c in commands if c.call is not None]
        for task in (*runners, *calls):
            task.cancel()
        await asyncio.gather(*runners, *calls, return_exceptions=True)
        self._waiting.clear()
        self._runners.clear()
        self._begun.clear()
        now = self.hass.loop.time()
        owed = [c for c in commands if not c.told and c.deadline > now]

        async def refuse(command: Command) -> None:
            try:
                await self.client.confirm_unit_command(command.unit, command.id, False, REFUSED_STOPPED)
            except MassimoError as err:
                LOGGER.debug("the command %s could not be refused: %s", command.id, err)

        try:
            async with asyncio.timeout(STOP_WITHIN):
                await asyncio.gather(*(refuse(command) for command in owed))
        except TimeoutError:
            LOGGER.debug("not every command could be refused in time")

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
    def _service_changed(self, event: Event) -> None:
        """A service came or went: a script loaded after the entry, or
        changed, is an action's service."""
        if f"{event.data.get('domain')}.{event.data.get('service')}" in self._services:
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
        self._services = set()
        units: dict[str, Unit] = {}
        for sub in list(self.entry.subentries.values()):
            if sub.subentry_type != SUBENTRY_UNIT:
                continue
            key = source_key(sub.subentry_id)
            texts = await async_translations(self.hass, sub.data)
            services = await async_services(self.hass, action_services(sub.data))
            units[key] = build(self.hass, key, sub.title, sub.data, texts, self.units.get(key), services)
            self._services |= action_services(sub.data)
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
        appeared = new is not None and APPEARING in new.attributes and (old is None or APPEARING not in old.attributes)
        if (len(there) == 2 and described[0] != described[1]) or appeared:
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
            self._reconcile = True
            self._wake.set()
        elif event.kind == "unit_command":
            self._command(event.data)

    # -- commands ---------------------------------------------------------

    @callback
    def _command(self, data: Mapping[str, Any]) -> None:
        """A command to one of the units: it waits its turn behind the
        unit's commands that came before."""
        try:
            command = Command(
                id=str(data["command"]),
                unit=str(data["unit"]),
                key=str(data["source_key"]),
                item=str(data["item"]),
                value=data.get("value"),
                params=dict(data.get("params") or {}),
                deadline=self.hass.loop.time() + float(data.get("expires_in", 0)),
            )
        except (KeyError, TypeError, ValueError) as err:
            LOGGER.warning("Massimo sent a command to a heating unit that cannot be read: %r", err)
            return
        self._waiting.setdefault(command.key, deque()).append(command)
        if command.key not in self._runners:
            self._runners[command.key] = self.entry.async_create_background_task(
                self.hass, self._run(command.key), f"{DOMAIN} unit commands {command.key}"
            )

    async def _run(self, key: str) -> None:
        """Start a unit's commands one after another: each once the one
        before has ended, or Massimo has stopped waiting for it."""
        queue = self._waiting[key]
        try:
            while queue:
                command = queue.popleft()
                left = command.deadline - self.hass.loop.time()
                if left <= 0:
                    continue  # Massimo has ended it: neither started nor confirmed
                self._begun.add(command)
                command.call = self.entry.async_create_background_task(
                    self.hass, self._carry_out(command), f"{DOMAIN} unit command {command.id}"
                )
                # A call still running then goes on, and confirms late.
                await asyncio.wait({command.call}, timeout=left)
        finally:
            if self._runners.get(key) is asyncio.current_task():
                del self._runners[key]

    async def _carry_out(self, command: Command) -> None:
        """Call what the command names, and tell Massimo how it went."""
        try:
            error = await self._call(command)
            await self._confirm(command, error)
        finally:
            self._begun.discard(command)

    async def _call(self, command: Command) -> str | None:
        """Carry a command out: None where the call returned, else why
        it is refused."""
        if (unit := self.units.get(command.key)) is None:
            return REFUSED_UNIT
        sort, _, name = command.item.partition(":")
        call: Call
        if sort == "field" and (part := unit.parts.get(name)) is not None:
            if part.write is None:
                return REFUSED_READ_ONLY
            call = part.write(command.value)
        elif sort == "action" and (action := unit.actions.get(name)) is not None:
            call = action.call(command.params)
        else:
            return REFUSED_ITEM
        data = dict(call.data)
        if call.entity_id is not None:
            # Home Assistant skips an entity it cannot reach without an
            # error: that is no command carried out.
            state = self.hass.states.get(call.entity_id)
            if state is None or state.state == STATE_UNAVAILABLE:
                return REFUSED_GONE
            data["entity_id"] = call.entity_id
        try:
            await self.hass.services.async_call(call.domain, call.service, data, blocking=True, context=Context())
        except Exception as err:  # noqa: BLE001 - whatever the call raises refuses the command
            LOGGER.debug("the command %s failed: %r", command.id, err)
            return cut(str(err) or type(err).__name__)
        return None

    async def _confirm(self, command: Command, error: str | None) -> None:
        """Tell Massimo a command's outcome; while Massimo cannot be
        reached, again for five minutes."""
        wait = RECONNECT_FIRST.total_seconds()
        until = self.hass.loop.time() + CONFIRM_FOR.total_seconds()
        while True:
            try:
                await self.client.confirm_unit_command(command.unit, command.id, error is None, error)
            except MassimoConnectionError as err:
                if self.hass.loop.time() + wait > until:
                    LOGGER.warning(
                        "Massimo was not told how the command %s to a heating unit went: %s", command.id, err
                    )
                    return
                await asyncio.sleep(wait)
                wait = min(wait * 2, RECONNECT_LAST.total_seconds())
                continue
            except MassimoError as err:
                # Massimo has ended the command, or takes nothing of this
                # key now: nothing more to tell.
                LOGGER.debug("the command %s was not confirmed: %s", command.id, err)
            command.told = True
            return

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
        if self._reconcile:
            await self._delete_strays()

    async def _delete_strays(self) -> None:
        """Delete at Massimo the units it lists of this entry's key that
        are none here: one removed while Massimo could not be told and
        the kept key was lost. A Massimo that has no such list is left."""
        self._reconcile = False
        try:
            listed = await self.client.unit_source_keys()
        except MassimoNotFoundError:
            return
        for key in listed:
            if key not in self.units:
                LOGGER.info("Massimo has a heating unit %s that is none of %s: removed", key, self.entry.title)
                await self._delete(key)

    async def _sign(self) -> None:
        """A request of the entry's own key every 45 seconds while the
        stream is open, by which Massimo knows the source is alive. One
        that fails is left to the next: the stream says the rest."""
        while True:
            await asyncio.sleep(SIGN_EVERY.total_seconds())
            if not self.connected or not self.units:
                continue
            try:
                await self.client.unit_source_keys()
            except MassimoError as err:
                LOGGER.debug("the units' sign of life failed: %s", err)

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
        # Every field with its value, None where it has none: a value
        # Massimo holds and Home Assistant lost is taken back.
        now = {name: values.get(name) for name in unit.parts}
        sent = {} if whole else self._sent.get(key, {})
        changed = now if whole else {name: value for name, value in now.items() if sent.get(name) != value}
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
        self._sent[key] = sent | changed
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
