"""The client's unit routes against a real Massimo server: a source's
description, state and removal of a heating unit, the units' stream, and
a command's confirmation (Massimo's docs/api-v1.md, "Units")."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator

import aiohttp
import pytest

from custom_components.massimo.api import (
    MassimoClient,
    MassimoError,
    MassimoNotFoundError,
    MassimoRefusedError,
    StreamEvent,
)

from .conftest import Server, command, set_unit_field, unit

DESCRIPTION = {
    "kind": "heat_source",
    "lang": "en",
    "labels": {"en": "Boiler"},
    "fields": [
        {
            "key": "mode",
            "role": "mode",
            "type": "enum",
            "writable": True,
            "labels": {"en": "Mode"},
            "options": [{"value": "standby"}, {"value": "heating"}],
        },
        {"key": "flow", "type": "number", "unit": "°C"},
    ],
}


@pytest.fixture
async def client(units_server: Server, socket_enabled: None) -> AsyncIterator[MassimoClient]:
    """A client with the registered integration's own key."""
    async with aiohttp.ClientSession() as session:
        yield MassimoClient(session, units_server.url, units_server.key)


@pytest.fixture
async def source_key(client: MassimoClient) -> AsyncIterator[str]:
    """A source key of the test's own, its unit removed after it: an
    integration has 32 units at most."""
    key = f"t-{secrets.token_hex(4)}"
    yield key
    try:
        await client.delete_unit(key)
    except MassimoError:
        pass


async def _commands(client: MassimoClient, count: int, seconds: float = 15) -> list[StreamEvent]:
    """Reads the units' stream until it has sent that many commands."""
    out: list[StreamEvent] = []

    async def read() -> None:
        async for ev in client.unit_events():
            if ev.kind == "unit_command":
                out.append(ev)
                if len(out) >= count:
                    return

    await asyncio.wait_for(read(), seconds)
    return out


async def test_a_unit_is_put_patched_and_removed(units_server: Server, client: MassimoClient, source_key: str) -> None:
    """A description makes a unit the owner reads, the same again is the
    same unit, a patch sets its values, and a delete takes it away."""
    put = await client.put_unit(source_key, DESCRIPTION)
    assert put["source_key"] == source_key and put["available"] is True
    seen = await asyncio.to_thread(unit, units_server, put["id"])
    assert seen and seen["label"] == "Boiler" and seen["values"] == {}

    assert (await client.put_unit(source_key, DESCRIPTION))["id"] == put["id"]

    await client.patch_unit_state(source_key, {"mode": "heating", "flow": 61.5})
    seen = await asyncio.to_thread(unit, units_server, put["id"])
    assert seen and seen["values"] == {"mode": "heating", "flow": 61.5}

    await client.patch_unit_state(source_key, available=False)
    seen = await asyncio.to_thread(unit, units_server, put["id"])
    assert seen and seen["available"] is False and seen["values"]["mode"] == "heating"

    await client.delete_unit(source_key)
    assert await asyncio.to_thread(unit, units_server, put["id"]) is None
    with pytest.raises(MassimoNotFoundError) as gone:
        await client.delete_unit(source_key)
    assert gone.value.code == "unit_unknown"


async def test_one_bad_value_refuses_the_whole_patch(
    units_server: Server, client: MassimoClient, source_key: str
) -> None:
    """A value that is no option of its field refuses the patch, the
    good value beside it too, and so does a null for what is no field."""
    put = await client.put_unit(source_key, DESCRIPTION)
    with pytest.raises(MassimoError) as refused:
        await client.patch_unit_state(source_key, {"mode": "party", "flow": 40.0})
    assert not isinstance(refused.value, MassimoRefusedError)
    with pytest.raises(MassimoError):
        await client.patch_unit_state(source_key, {"flow": 40.0, "nothing": None})
    seen = await asyncio.to_thread(unit, units_server, put["id"])
    assert seen and seen["values"] == {}


async def test_a_null_takes_a_value_back(units_server: Server, client: MassimoClient, source_key: str) -> None:
    """A null for a field takes its value back, and one for a value the
    unit does not hold changes nothing."""
    put = await client.put_unit(source_key, DESCRIPTION)
    await client.patch_unit_state(source_key, {"mode": "heating", "flow": 40.0})
    await client.patch_unit_state(source_key, {"flow": None})
    await client.patch_unit_state(source_key, {"flow": None})
    seen = await asyncio.to_thread(unit, units_server, put["id"])
    assert seen and seen["values"] == {"mode": "heating"}


async def test_a_source_lists_its_own_keys(units_server: Server, client: MassimoClient, source_key: str) -> None:
    """The source's own key lists the keys of its units, and reading
    them keeps the unit connected while its stream is open."""
    put = await client.put_unit(source_key, DESCRIPTION)
    assert source_key in await client.unit_source_keys()
    reading = asyncio.create_task(_commands(client, 1))
    try:
        await asyncio.sleep(0.5)
        seen = await asyncio.to_thread(unit, units_server, put["id"])
        assert seen and seen["connected"] is True
    finally:
        reading.cancel()
    await client.delete_unit(source_key)
    assert source_key not in await client.unit_source_keys()


async def test_a_key_typed_by_hand_is_no_source(units_server: Server, socket_enabled: None) -> None:
    """Only a registered integration's own key writes a unit."""
    async with aiohttp.ClientSession() as session:
        typed = MassimoClient(session, units_server.url, units_server.typed_key)
        with pytest.raises(MassimoRefusedError) as refused:
            await typed.put_unit(f"t-{secrets.token_hex(4)}", DESCRIPTION)
    assert refused.value.code == "unit_source_only"


async def test_a_command_comes_on_the_stream_and_is_confirmed(
    units_server: Server, client: MassimoClient, source_key: str
) -> None:
    """A command made while the stream is open comes on it; the first
    confirmation ends it, and a second changes nothing."""
    put = await client.put_unit(source_key, DESCRIPTION)
    reading = asyncio.create_task(_commands(client, 1))
    await asyncio.sleep(0.5)  # the stream is open before the command is made
    sent = await asyncio.to_thread(set_unit_field, units_server, put["id"], "mode", "heating")
    (event,) = await reading
    data = event.data
    assert data["command"] == sent["id"] and data["unit"] == put["id"] and data["source_key"] == source_key
    assert data["item"] == "field:mode" and data["value"] == "heating" and 0 < data["expires_in"] <= 60
    assert event.id is None

    done = await client.confirm_unit_command(put["id"], data["command"], True)
    assert done["state"] == "acknowledged"
    again = await client.confirm_unit_command(put["id"], data["command"], False, "too late")
    assert again["state"] == "acknowledged"
    assert (await asyncio.to_thread(command, units_server, sent["id"]))["state"] == "acknowledged"


async def test_a_command_made_before_the_stream_waits_for_it(
    units_server: Server, client: MassimoClient, source_key: str
) -> None:
    """A command made while its source has no stream goes to the next
    one; a refusal ends it as failed, with the source's text."""
    put = await client.put_unit(source_key, DESCRIPTION)
    sent = await asyncio.to_thread(set_unit_field, units_server, put["id"], "mode", "standby")
    (event,) = await _commands(client, 1)
    assert event.data["command"] == sent["id"] and event.data["value"] == "standby"

    done = await client.confirm_unit_command(put["id"], sent["id"], False, "the boiler is locked")
    assert done["state"] == "failed"
    read = await asyncio.to_thread(command, units_server, sent["id"])
    assert read["state"] == "failed" and "the boiler is locked" in str(read.get("result"))
    with pytest.raises(MassimoNotFoundError) as unknown:
        await client.confirm_unit_command(put["id"], "00000000-0000-7000-8000-000000000000", True)
    assert unknown.value.code == "command_unknown"
