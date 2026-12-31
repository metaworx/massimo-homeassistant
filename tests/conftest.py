"""Fixtures: a real Massimo server against Massimo's fake Cube.

The tests run against ``massimo serve`` and ``massimo fakecube``, as
Massimo's own UI suite does, rather than against mocks. MASSIMO_BIN names
the massimo binary (default: massimo on the PATH); without one the tests
that need a server are skipped, or fail where MASSIMO_REQUIRED is set, as CI
sets it.

The fake Cube serves Massimo's fixture ``rooms`` (its
internal/cubelan/fakecube/fixture.go): room 1 "Wohnen" with a wall
thermostat and two radiator thermostats, room 2 "Schlafen" with three
radiator thermostats, room 3 "Flur" with a window contact alone. It carries
out what it acknowledges, as the devices would, and its control port sets a
device's state as a device's report would; the server reads its device list
every second.

The tests read the server as the integration does, with ``?devices=real``:
Massimo's default view adds a virtual wall thermostat to each room without a
real one.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_socket

pytest_plugins = "pytest_homeassistant_custom_component"

SERIAL = "KEQ0000100"

# The installation id each test's Home Assistant has, the one the
# integration registered from: 32 hex digits, as instance_id makes them.
INSTANCE = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Every test may load the integration from custom_components."""


@pytest.fixture(autouse=True)
def installation_id(hass_storage: dict[str, object]) -> str:
    """Every test's Home Assistant is the installation the fixture's
    integration registered from."""
    hass_storage["core.uuid"] = {"version": 1, "key": "core.uuid", "data": {"uuid": INSTANCE}}
    return INSTANCE


@dataclass(frozen=True)
class Server:
    """A running Massimo server: its address, the owner's token, the key of
    an integration registered from INSTANCE (``integration`` its uuid), and
    a key typed by hand, of an operator."""

    url: str
    owner: str
    key: str
    integration: str
    typed_key: str
    serial: str
    node_id: str
    port: int
    control: str


def _wait_line(log: Path, pattern: str, what: str, seconds: float = 15) -> re.Match[str]:
    """Waits for a line of a program's log and returns its match."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if log.exists() and (m := re.search(pattern, log.read_text(errors="replace"))):
            return m
        time.sleep(0.1)
    raise RuntimeError(f"{what} did not start; its log:\n{log.read_text(errors='replace') if log.exists() else ''}")


def http(
    method: str, url: str, token: str | None, body: object | None = None, headers: dict[str, str] | None = None
) -> object:
    """A blocking request to the server, for the fixtures and the tests."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=130) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


# The owner's password on a server that asks for one, by the server's
# address: made when it first asks, never written anywhere.
_PASSWORDS: dict[str, str] = {}


def owner_http(method: str, url: str, owner: str, body: object | None = None) -> object:
    """A request of the owner's that gives access, such as approving an
    integration: a newer Massimo asks for the owner's password with it
    (its docs/api-v1.md, "The password asked again"), so the owner is given
    a first password, which asks nothing, and the request goes again with
    a proof of it; an older Massimo just answers."""
    try:
        return http(method, url, owner, body)
    except urllib.error.HTTPError as err:
        answer = json.loads(err.read() or b"{}") if err.code == 403 else {}
        if answer.get("code") != "password_needed":
            raise
    base, user = url.split("/api/")[0], answer["params"]["user"]
    if base not in _PASSWORDS:
        _PASSWORDS[base] = secrets.token_urlsafe(18)
        http("PUT", f"{base}/api/v1/users/{user}", owner, {"password": _PASSWORDS[base]})
    login = {"user": user, "password": _PASSWORDS[base], "purpose": "proof"}
    proof = http("POST", base + "/api/v1/login", None, login)["proof"]  # type: ignore[index]
    return http(method, url, owner, body, {"X-Massimo-Password-Proof": proof})


@pytest.fixture(scope="session")
def massimo_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    """The fake Cube and a server connected to it, for the whole session."""
    binary = os.environ.get("MASSIMO_BIN") or shutil.which("massimo")
    if not binary:
        if os.environ.get("MASSIMO_REQUIRED"):
            pytest.fail("MASSIMO_REQUIRED is set, and MASSIMO_BIN is missing")
        pytest.skip("MASSIMO_BIN is needed for a server")
    # Home Assistant's harness blocks sockets for each test; the fixture's
    # own requests go to the loopback only.
    pytest_socket.enable_socket()
    work = tmp_path_factory.mktemp("massimo")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(work)}
    procs: list[subprocess.Popen[bytes]] = []
    try:
        fake_log = work / "fakecube.log"
        procs.append(
            subprocess.Popen(
                [
                    binary,
                    "fakecube",
                    "-fixture",
                    "rooms",
                    "-listen",
                    "127.0.0.1:0",
                    "-discovery",
                    "127.0.0.1:0",
                    "-control",
                    "127.0.0.1:0",
                    # A boost ends after this, not after the devices' minutes.
                    "-boost-for",
                    "4s",
                ],
                cwd=work,
                env=env,
                stdout=fake_log.open("wb"),
                stderr=subprocess.STDOUT,
            )
        )
        cube = _wait_line(fake_log, r"fake cube listening on (127\.0\.0\.1:\d+)", "the fake Cube").group(1)
        disc = _wait_line(fake_log, r"answering discovery on (127\.0\.0\.1:\d+)", "the fake Cube's discovery").group(1)
        control = _wait_line(fake_log, r"control listening on (127\.0\.0\.1:\d+)", "the fake Cube's control").group(1)
        owner = secrets.token_hex(16)
        serve_log = work / "serve.log"
        procs.append(
            subprocess.Popen(
                # A write the fake Cube carried out shows in its next device
                # list, which the server polls: every second here, a minute
                # by default.
                [
                    binary,
                    "serve",
                    "-proxy",
                    "off",
                    "-listen",
                    "127.0.0.1:0",
                    "-poll",
                    "1s",
                    "-update-status",
                    str(work / "no-update-status.json"),
                    "-discover-target",
                    disc,
                    "-discover-listen",
                    "127.0.0.1:0",
                    "-discover-interval",
                    "0",
                ],
                cwd=work,
                env=env
                | {
                    "MASSIMO_API_TOKEN": owner,
                    f"MASSIMO_CUBE_{SERIAL}_ADDRESS": cube,
                    f"MASSIMO_CUBE_{SERIAL}_NAME": "Fake Cube",
                },
                stdout=serve_log.open("wb"),
                stderr=subprocess.STDOUT,
            )
        )
        port = int(_wait_line(serve_log, r'msg="api listening"[^\n]*? addr=127\.0\.0\.1:(\d+)', "the server").group(1))
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20
        while True:
            cubes = http("GET", url + "/api/v1/cubes", owner)
            if any(c.get("serial") == SERIAL and c.get("connected") for c in cubes):  # type: ignore[union-attr]
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"the server did not connect to the fake Cube; its log:\n{serve_log.read_text()}")
            time.sleep(0.2)
        key, integration = register(url, owner, "homeassistant")
        http("POST", url + "/api/v1/users", owner, {"name": "hand", "role": "operator"})
        made = http("POST", url + "/api/v1/users/hand/tokens", owner, {"label": "tests"})
        typed = made.get("token") or made.get("secret")  # type: ignore[union-attr]
        node = http("GET", url + "/healthz", None).get("node_id", "")  # type: ignore[union-attr]
        yield Server(
            url=url,
            owner=owner,
            key=key,
            integration=integration,
            typed_key=typed,
            serial=SERIAL,
            node_id=node,
            port=port,
            control=f"http://{control}",
        )
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


def register(url: str, owner: str, name: str, instance: str = INSTANCE) -> tuple[str, str]:
    """Registers an integration as the owner would, approving its request
    (Massimo's docs/api-v1.md, "Integrations"): its key and its uuid."""
    request = http(
        "POST",
        url + "/api/v1/integrations/requests",
        None,
        {"kind": "homeassistant", "name": name, "instance_id": instance, "url": "", "version": "test"},
    )
    uuid, code = request["id"], request["code"]  # type: ignore[index]
    owner_http("POST", f"{url}/api/v1/integrations/{uuid}/approve", owner, {})
    collected = http("GET", f"{url}/api/v1/integrations/requests/{uuid}?code={code}", None)
    return collected["key"], uuid  # type: ignore[index]


def integration_users(server: Server) -> list[dict]:
    """The registered integration's users, as Massimo lists them."""
    return http("GET", f"{server.url}/api/v1/integrations/{server.integration}", server.owner)["users"]  # type: ignore[index]


def rooms(server: Server) -> list[dict]:
    """The rooms with their real devices, as the integration reads them."""
    return http("GET", f"{server.url}/api/v1/cubes/{server.serial}/rooms?devices=real", server.owner)  # type: ignore[return-value]


def set_state(server: Server, rf_address: str, **fields: object) -> None:
    """Sets a device's state on the fake Cube, as the device's report
    would; the server sees it at its next read of the device list."""
    http("PUT", f"{server.control}/devices/{rf_address}/state", None, fields)


def thermostat_room(server: Server) -> dict:
    """The first room with a thermostat, as the API describes it."""
    for room in rooms(server):
        if any("thermostat" in (d.get("type") or "") for d in room.get("devices") or []):
            return room
    raise AssertionError("the fake Cube has no room with a thermostat")


def stream_has_ids(server: Server) -> bool:
    """Whether the server's event stream carries ids (Massimo's AP
    HomeAssistant, Block 1): its first connection's state burst ends with
    one."""
    req = urllib.request.Request(f"{server.url}/api/v1/cubes/{server.serial}/events")
    req.add_header("Authorization", f"Bearer {server.owner}")
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            blank = 0
            for raw in resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("id:"):
                    return True
                if line.startswith(":") or blank > 64:
                    return False  # the keep-alive: the burst is over
                blank += not line
    except TimeoutError:
        pass  # the burst ended without an id, and nothing came after it
    return False


def has_units(server: Server) -> bool:
    """Whether the server has heating units (its feature ``units``,
    Massimo 0.23): the unit tests skip without."""
    features = http("GET", server.url + "/healthz", None).get("features") or {}  # type: ignore[union-attr]
    return "units" in features


@pytest.fixture
def units_server(massimo_server: Server, socket_enabled: None) -> Server:
    """The server, for a test that needs heating units."""
    if not has_units(massimo_server):
        pytest.skip("this Massimo has no heating units (the feature units)")
    return massimo_server


def units(server: Server) -> list[dict]:
    """The heating units as the owner reads them; a source never reads
    its own."""
    return http("GET", server.url + "/api/v1/units", server.owner)  # type: ignore[return-value]


def unit(server: Server, unit_id: str) -> dict | None:
    """One unit as the owner reads it, or None where the server has none."""
    return next((u for u in units(server) if u["id"] == unit_id), None)


def set_unit_field(server: Server, unit_id: str, field: str, value: object) -> dict:
    """A command to a unit as a user with units.control sends it: the
    command's id and state."""
    return http("POST", f"{server.url}/api/v1/units/{unit_id}/set", server.owner, {"field": field, "value": value})  # type: ignore[return-value]


def run_unit_action(server: Server, unit_id: str, key: str, params: dict | None = None) -> dict:
    """An action of a unit run as a user with units.control runs it."""
    return http("POST", f"{server.url}/api/v1/units/{unit_id}/actions/{key}", server.owner, {"params": params or {}})  # type: ignore[return-value]


def command(server: Server, command_id: str) -> dict:
    """A command as the owner reads it: its state and result."""
    return http("GET", f"{server.url}/api/v1/commands/{command_id}", server.owner)  # type: ignore[return-value]


@pytest.fixture
def service_descriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Home Assistant's descriptions of its services, readable here.

    Reading them imports every base component, to check the features a
    services.yaml names, and the test harness lacks what some of those
    need (conversation's hassil, camera's turbojpeg), as a full Home
    Assistant does not. The ones that cannot be imported are left out,
    which at worst leaves their own services without a description."""
    import importlib

    from homeassistant.helpers import service

    names = ("alarm_control_panel", "climate", "cover", "fan", "humidifier", "light", "lock", "water_heater")
    components = {}
    for name in names:
        try:
            components[name] = importlib.import_module(f"homeassistant.components.{name}")
        except ImportError:
            continue
    monkeypatch.setattr(service, "_base_components", lambda: components)
