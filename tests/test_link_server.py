"""Device registration belongs to the relay, independently of the Mac pairing event."""

import asyncio
import base64
import hashlib
import json
import secrets
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.typing import Origin

from dqx.link.keys import Identity, b64u, device_id, generate
from dqx.link.relay import RelayClosed, Session, SystemClock
from dqx.link.server import HOST, Relay


@asynccontextmanager
async def serving(path: Path) -> AsyncIterator[Relay]:
    server = Relay(devices=path)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def register(
    server: Relay, identity: Identity, token: str, role: str = "client"
) -> None:
    async with Session.open(
        server.url, identity, token, role, SystemClock(), lambda frame: None
    ):
        assert server.online(device_id(identity.public))


async def test_existing_device_file_retains_claims_across_restarts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "devices.json"
    mac = generate()
    name = device_id(mac.public)
    token = secrets.token_urlsafe(32)
    # The deployed relay stores unpadded base64url digests and millisecond timestamps.
    digest = (
        base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest())
        .decode()
        .rstrip("=")
    )
    record = {
        "role": "client",
        "identityKey": b64u(mac.public),
        "tokenHash": digest,
        "firstSeen": 123,
        "lastSeen": 456,
    }
    path.write_text(json.dumps({name: record}))
    host = generate()
    host_token = secrets.token_urlsafe(32)
    async with serving(path) as server:
        with pytest.raises(RelayClosed, match="AUTH_INVALID"):
            await register(server, mac, secrets.token_urlsafe(32))
        with pytest.raises(RelayClosed, match="AUTH_INVALID"):
            await register(server, mac, token, "host")
        await asyncio.gather(
            register(server, mac, token), register(server, host, host_token, "host")
        )
        text = path.read_text()
        assert token not in text and host_token not in text
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        saved = json.loads(text)
        assert saved[name] | {"lastSeen": 456} == record
        assert set(saved) == {name, device_id(host.public)}
    async with serving(path) as restarted:
        with pytest.raises(RelayClosed, match="AUTH_INVALID"):
            await register(restarted, host, secrets.token_urlsafe(32), "host")
        await register(restarted, host, host_token, "host")
        await register(restarted, mac, token)


async def test_registration_is_never_acknowledged_if_save_fails(tmp_path: Path) -> None:
    path = tmp_path / "devices.json"
    mac = generate()
    async with serving(path) as server:
        path.mkdir()
        with pytest.raises(RelayClosed, match="REGISTRY_UNAVAILABLE"):
            await register(server, mac, secrets.token_urlsafe(32))
        assert not server.online(device_id(mac.public))
        path.rmdir()
        await register(server, mac, secrets.token_urlsafe(32))


async def test_invalid_registry_stops_startup_without_resetting_devices(
    tmp_path: Path,
) -> None:
    path = tmp_path / "devices.json"
    path.write_text('{"device":{}}')
    with pytest.raises(ValueError, match="Invalid relay registration"):
        await Relay(devices=path).start()
    assert path.read_text() == '{"device":{}}'


async def test_loopback_health_and_native_only_websocket(tmp_path: Path) -> None:
    async with serving(tmp_path / "devices.json") as server:
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.get(f"http://{HOST}:{server.port}/healthz")
            assert response.status_code == 200 and response.text == "ok\n"
        with pytest.raises(InvalidStatus) as refusal:
            await connect(server.url, origin=Origin("https://example.org"), proxy=None)
        assert refusal.value.response.status_code == 403
