"""A client for Massimo's HTTP API.

The API is described in Massimo's ``docs/api-v1.md``. This module depends
on aiohttp alone, so that it can be tested without Home Assistant.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp


class MassimoError(Exception):
    """An error the server answered or a request that failed; ``code`` is
    the answer's code where it carried one, such as unit_unknown."""

    code: str | None = None


class MassimoConnectionError(MassimoError):
    """The server could not be reached, or the connection broke."""


class MassimoAuthError(MassimoError):
    """The API key is missing, wrong, revoked, or not allowed this."""


class MassimoRefusedError(MassimoAuthError):
    """Massimo refused a call of a registered integration, naming in
    ``code`` the link of the chain that refused (Massimo's docs/api-v1.md,
    "Acting for an integration's users"): bad_header, not_integration,
    integration_disabled, instance_pending, user_disabled or forbidden."""

    def __init__(self, message: str, code: str) -> None:
        """Keep the refusal's code beside the message."""
        super().__init__(message)
        self.code = code


class MassimoRegistrationOffError(MassimoError):
    """The server takes no registration requests (its setting
    integrations.requests), or too many came from this address."""


class MassimoRegistrationGoneError(MassimoError):
    """A registration request refused, expired, or its key collected and
    used, or the code is not its own."""


class MassimoDiscardedError(MassimoError):
    """The Cube discarded the command, as it does when its radio budget is
    spent; nothing was sent."""


class MassimoNotFoundError(MassimoError):
    """The server has no such thing."""


class MassimoChangedError(MassimoError):
    """A write named the tag of what it read, and that changed since, in
    another client, at a device, or by a write still on its way; nothing
    was sent. ``etag`` is the current tag."""

    def __init__(self, message: str, etag: str | None) -> None:
        """Keep the current tag beside the message."""
        super().__init__(message)
        self.etag = etag


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """An event of a Cube's event stream.

    ``id`` is the event's id where the server sent one: the stream's events
    carry one, the state burst of a first connection only on its last
    event. A client resumes after the last id it read.

    The kind ``open`` is the client's own, not the server's: it comes first,
    once the server has answered, so that a reader knows the stream is up
    even when there is nothing to resume.
    """

    kind: str
    data: dict[str, Any]
    id: str | None


# The devices the integration reads, as Massimo's ?devices= names them:
# "real" on a Massimo without virtual wall thermostats (the feature vwt), which
# ignores the parameter, "all" on one with them, each room's then among them.
DEVICES_REAL = "real"
DEVICES_ALL = "all"

# The header that names the user a registered integration's call acts for.
ON_BEHALF = "X-MassimoHA-On-Behalf-Of"
# The levels a call through an integration has, and the longest name
# Massimo takes, in bytes.
LEVEL_VIEW = "view"
LEVEL_CONTROL = "control"
LEVEL_ADMIN = "admin"
SYSTEM = "system"
NAME_BYTES = 128


def on_behalf(
    subject: str, level: str, instance: str, name: str | None = None, *, system_generated: bool = False
) -> str:
    """The header naming the user a call acts for: the user's id or
    ``system``, the call's level, the installation id, and the user's name,
    in RFC 8187's notation, so that any character passes, cut to what
    Massimo takes."""
    parts = [f"id={subject}", f"level={level}", f"instance={instance}"]
    if name:
        cut = name.encode()[:NAME_BYTES].decode(errors="ignore")
        parts.append("name*=UTF-8''" + quote(cut, safe=""))
    if system_generated:
        parts.append("system_generated")
    return "; ".join(parts)


# The codes of a 400 that refuse the call itself, a link of the chain (the
# header); any other 400 is about what was sent.
REFUSALS = frozenset({"bad_header"})

# A write waits for the Cube's answer, up to two minutes when the radio
# budget is spent (Massimo's docs/api-v1.md, the setpoint routes).
WRITE_TIMEOUT = 130


class MassimoClient:
    """Talks to one Massimo server, with an API key or, for a server
    without users, without one."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        api_key: str | None = None,
        *,
        timeout: float = 10,
        write_timeout: float = WRITE_TIMEOUT,
    ) -> None:
        """Initialise the client for the server at url."""
        self._session = session
        self.url = url.rstrip("/")
        self._key = api_key or None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._write_timeout = aiohttp.ClientTimeout(total=write_timeout)
        # Set from the server's features once its health is read: which
        # devices to read, and whether a lost write may be sent again.
        self.devices = DEVICES_REAL
        self.retry_writes = True
        self._on_behalf: str | None = None

    def acting_for(self, header: str | None) -> MassimoClient:
        """A client of the same server and key whose calls act for the
        user the header names; this client itself without one."""
        if not header:
            return self
        other = copy.copy(self)
        other._on_behalf = header
        return other

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {"Accept": accept}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        if self._on_behalf:
            headers[ON_BEHALF] = self._on_behalf
        return headers

    @staticmethod
    async def _check(resp: aiohttp.ClientResponse) -> None:
        if resp.status < 400:
            return
        text = (await resp.text()).strip()
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        code = answer.get("code") if isinstance(answer.get("code"), str) else None
        message = f"{resp.status}: {text}"
        err: MassimoError
        if resp.status in (401, 403) or (resp.status == 400 and code in REFUSALS):
            if code and resp.status != 401:
                raise MassimoRefusedError(message, code)
            raise MassimoAuthError(message)
        if resp.status == 412:
            err = MassimoChangedError(message, answer.get("etag") or resp.headers.get("ETag", "").strip('"') or None)
        elif resp.status == 404:
            err = MassimoNotFoundError(message)
        else:
            err = MassimoError(message)
        err.code = code
        raise err

    async def _get(self, path: str) -> Any:
        try:
            async with self._session.get(self.url + path, headers=self._headers(), timeout=self._timeout) as resp:
                await self._check(resp)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MassimoConnectionError(f"{path}: {err}") from err

    async def _write(self, method: str, path: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
        """A write, with an Idempotency-Key, so that the one retry after a
        lost answer gets the first request's outcome and sends nothing to
        the Cube again; without the server's idempotency, it is not sent
        again."""
        headers = self._headers() | {"Idempotency-Key": uuid.uuid4().hex} | (headers or {})
        attempts = (1, 2) if self.retry_writes else (2,)
        for attempt in attempts:
            try:
                async with self._session.request(
                    method, self.url + path, json=body, headers=headers, timeout=self._write_timeout
                ) as resp:
                    await self._check(resp)
                    answer = await resp.json(content_type=None)
                break
            except (aiohttp.ClientError, TimeoutError) as err:
                if attempt == 2:
                    raise MassimoConnectionError(f"{path}: {err}") from err
                await asyncio.sleep(1)
        if isinstance(answer, dict) and answer.get("discarded"):
            raise MassimoDiscardedError(f"{path}: the Cube discarded the command")
        return answer

    async def ui_file(self, name: str) -> tuple[bytes, str]:
        """One of the web UI's files, which Massimo serves without sign-in,
        such as week-program.js or i18n/de.json: its bytes and content
        type."""
        path = f"/ui/{name}"
        try:
            async with self._session.get(self.url + path, timeout=self._timeout) as resp:
                await self._check(resp)
                return await resp.read(), resp.content_type
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MassimoConnectionError(f"{path}: {err}") from err

    async def health(self) -> dict[str, Any]:
        """The server's health: its version, start and node_id."""
        return await self._get("/healthz")

    async def me(self) -> dict[str, Any]:
        """Who the key is: the server's mode, the user, the capabilities;
        ``integration``, the registered integration whose key it is, or
        null; with the header, ``acts_for``."""
        return await self._get("/api/v1/me")

    async def request_registration(self, name: str, instance_id: str, url: str, version: str) -> dict[str, Any]:
        """Ask to be registered, without a key: the request's ``id``, the
        ``code`` to show, and when it expires. The owner approves it in
        Massimo."""
        path = "/api/v1/integrations/requests"
        body = {"kind": "homeassistant", "name": name, "instance_id": instance_id, "url": url, "version": version}
        try:
            async with self._session.post(
                self.url + path, json=body, headers={"Accept": "application/json"}, timeout=self._timeout
            ) as resp:
                if resp.status in (403, 429):
                    raise MassimoRegistrationOffError(f"{resp.status}: {(await resp.text()).strip()}")
                await self._check(resp)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MassimoConnectionError(f"{path}: {err}") from err

    async def collect_registration(self, request_id: str, code: str) -> dict[str, Any] | None:
        """The key of an approved request, with its ``integration``; None
        while the request waits."""
        path = f"/api/v1/integrations/requests/{quote(request_id)}?code={quote(code)}"
        try:
            async with self._session.get(
                self.url + path, headers={"Accept": "application/json"}, timeout=self._timeout
            ) as resp:
                if resp.status == 202:
                    return None
                if resp.status in (404, 410):
                    raise MassimoRegistrationGoneError(f"{resp.status}: {(await resp.text()).strip()}")
                await self._check(resp)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MassimoConnectionError(f"{path}: {err}") from err

    async def cubes(self) -> list[dict[str, Any]]:
        """The Cubes the server serves; those discovery merely found are
        left out."""
        return [c for c in await self._get("/api/v1/cubes") if c.get("configured")]

    async def rooms(self, serial: str) -> list[dict[str, Any]]:
        """A Cube's rooms, each with its devices as ``devices`` says."""
        return await self._get(f"/api/v1/cubes/{quote(serial)}/rooms?devices={self.devices}")

    async def device(self, serial: str, rf_address: str) -> dict[str, Any]:
        """One device with its configuration; for a room's virtual wall
        thermostat, the room's configuration, its settings and its
        programme's tag."""
        return await self._get(f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}")

    async def set_setpoint(self, serial: str, rf_address: str, body: dict[str, Any]) -> dict[str, Any]:
        """A device's mode and setpoint; for a room's virtual wall
        thermostat, the room's."""
        return await self._write("PUT", f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}/setpoint", body)

    async def program(self, serial: str, rf_address: str) -> dict[str, Any]:
        """A device's week programme, keyed by weekday, with its tag
        (``etag``), ``pending`` and ``program_consistent``; for a room's
        virtual wall thermostat, the room's."""
        return await self._get(f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}/program")

    async def set_program(
        self, serial: str, rf_address: str, days: dict[str, Any], etag: str | None = None
    ) -> dict[str, Any]:
        """Write days of a week programme; with the tag read, refused with
        MassimoChangedError where the programme changed since. The answer
        carries the new tag."""
        headers = {"If-Match": f'"{etag}"'} if etag else None
        path = f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}/program"
        return await self._write("PUT", path, days, headers)

    async def set_device_config(self, serial: str, rf_address: str, body: dict[str, Any]) -> dict[str, Any]:
        """A device's settings; for a room's virtual wall thermostat, the
        room's, and its own such as temp_method."""
        return await self._write("PUT", f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}/config", body)

    async def set_lock(self, serial: str, rf_address: str, locked: bool) -> dict[str, Any]:
        """Lock or unlock a thermostat's buttons; its next report shows
        ``panel_locked``."""
        return await self._write(
            "PUT", f"/api/v1/cubes/{quote(serial)}/devices/{quote(rf_address)}/lock", {"locked": locked}
        )

    async def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """A write that is safe to repeat as it is, a unit's description,
        state, removal or a command's confirmation: sent again once where
        its answer was lost, and no command of the server's."""
        for attempt in (1, 2):
            try:
                async with self._session.request(
                    method, self.url + path, json=body, headers=self._headers(), timeout=self._timeout
                ) as resp:
                    await self._check(resp)
                    return await resp.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError) as err:
                if attempt == 2:
                    raise MassimoConnectionError(f"{path}: {err}") from err
                await asyncio.sleep(1)
        return None

    async def put_unit(self, source_key: str, description: dict[str, Any]) -> dict[str, Any]:
        """Put a heating unit's whole description under the source's own
        key (Massimo's docs/api-v1.md, "Units"): a new unit, or the change
        of the one there is. The answer has the unit's ``id``. Only a
        registered integration's own key may: unit_source_only else."""
        return await self._send("PUT", f"/api/v1/units/{quote(source_key, safe='')}", description)

    async def patch_unit_state(
        self, source_key: str, values: dict[str, Any] | None = None, available: bool | None = None
    ) -> dict[str, Any]:
        """A unit's changed values, and whether it is available. None
        for a field takes its value back. One value its field does not
        allow, or one of no field, refuses the whole patch (400); a
        unit the server does not have is MassimoNotFoundError."""
        body: dict[str, Any] = {}
        if values:
            body["values"] = values
        if available is not None:
            body["available"] = available
        return await self._send("PATCH", f"/api/v1/units/{quote(source_key, safe='')}/state", body)

    async def delete_unit(self, source_key: str) -> None:
        """Remove a unit; one the server does not have is
        MassimoNotFoundError."""
        await self._send("DELETE", f"/api/v1/units/{quote(source_key, safe='')}")

    async def unit_source_keys(self) -> list[str]:
        """The source keys of the units Massimo has of this key's
        integration, the oldest first. It changes nothing, and is a sign
        of life: Massimo counts a source as connected while a request
        of its own key came within the last 90 seconds."""
        answer = await self._get("/api/v1/unit-source-keys")
        return [str(key) for key in (answer or {}).get("source_keys") or []]

    async def confirm_unit_command(self, unit: str, command: str, ok: bool, error: str | None = None) -> dict[str, Any]:
        """Confirm or refuse a command to a unit, by the unit's id and the
        command's: the answer has the state the command has. The first
        confirmation ends the command."""
        body: dict[str, Any] = {"ok": ok}
        if not ok and error:
            body["error"] = error
        path = f"/api/v1/units/{quote(unit, safe='')}/commands/{quote(command, safe='')}"
        return await self._send("POST", path, body)

    def events(self, serial: str, last_event_id: str | None = None) -> AsyncIterator[StreamEvent]:
        """A Cube's event stream, from the last id read where one is given.

        The stream ends when the server ends it; the caller reconnects with
        the last id it read. A comment every 30 seconds keeps it alive, so a
        read that waits much longer means a dead connection.
        """
        url = f"{self.url}/api/v1/cubes/{quote(serial)}/events?devices={self.devices}"
        return self._stream(url, f"events of {serial}", last_event_id)

    def unit_events(self) -> AsyncIterator[StreamEvent]:
        """The units' stream with the integration's own key, on which the
        commands to its units come as ``unit_command``, without an id and
        never again. Nothing of the source's own units is replayed, so no
        last id is sent. Massimo writes a line every 30 seconds; a stream
        that brings nothing for 75 breaks, and is opened again, as
        Massimo asks of a source within 60 to 90."""
        return self._stream(f"{self.url}/api/v1/units/events", "events of the units", None, quiet=75)

    async def _stream(
        self, url: str, what: str, last_event_id: str | None, quiet: float = 90
    ) -> AsyncIterator[StreamEvent]:
        """An event stream of the server's, its ``open`` first."""
        headers = self._headers("text/event-stream")
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=quiet)
        try:
            async with self._session.get(url, headers=headers, timeout=timeout) as resp:
                await self._check(resp)
                yield StreamEvent("open", {}, None)
                kind = ""
                data: list[str] = []
                event_id: str | None = None
                async for raw in resp.content:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        if kind or data:
                            try:
                                payload = json.loads("\n".join(data)) if data else {}
                            except ValueError:
                                payload = {}
                            yield StreamEvent(kind or "message", payload, event_id)
                        kind, data, event_id = "", [], None
                        continue
                    if line.startswith(":"):
                        continue  # the keep-alive comment
                    field, _, value = line.partition(":")
                    value = value.removeprefix(" ")
                    if field == "event":
                        kind = value
                    elif field == "data":
                        data.append(value)
                    elif field == "id":
                        event_id = value
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MassimoConnectionError(f"{what}: {err}") from err
