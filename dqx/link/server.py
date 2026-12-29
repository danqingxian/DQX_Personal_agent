"""Loopback relay for the DQX and Mac processes. Only the endpoints open the tunnel."""

import argparse
import asyncio
import logging
import socket
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from uuid import uuid4

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from dqx.link.frames import (
    LINK_PATH,
    MAX_RELAY_FRAME,
    RELAY_CAPABILITY,
    VERSION,
    Frame,
    FrameError,
    control,
    parse_control,
)
from dqx.link.keys import device_id, unb64u
from dqx.link.registry import LinkError, Registry
from dqx.link.system import on_stop

HOST = socket.gethostbyname("localhost")
MAX_CONTROL_FRAME = 64 * 1024
MAX_FRAMES_PER_SECOND = 512
MAX_BYTES_PER_HOUR = 512 * MAX_RELAY_FRAME
MAX_BYTES_PER_SECOND = 8 * MAX_RELAY_FRAME
SLOW_CONSUMER_BYTES = 4 * MAX_RELAY_FRAME
LINK_SETUP = 30.0

# The frame that moves a connection from one stage to the next:
# (frame type, sender role, handshake step, stage) -> next stage.
STAGES: dict[tuple[str, str, int | None, str], str] = {
    ("connect.accepted", "host", None, "pending"): "accepted",
    ("secure.handshake", "client", 1, "accepted"): "handshake",
    ("secure.handshake", "host", 2, "handshake"): "ready",
    ("relay", "host", None, "ready"): "ready",
    ("relay", "client", None, "ready"): "ready",
}


def _request(socket: ServerConnection, request: Request) -> Response | None:
    if request.path == "/healthz":
        return socket.respond(200, "ok\n")
    if request.path != LINK_PATH:
        return socket.respond(404, "Not found\n")
    if len(socket.server.connections) >= 256:
        return socket.respond(429, "Too many connections\n")
    return None


@dataclass
class Peer:
    socket: ServerConnection
    id: str
    role: str
    key: str
    capabilities: list[str]
    last_pong: float
    outgoing: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    queued: int = 0
    nonce: str | None = None
    writer: asyncio.Task[None] | None = None


@dataclass
class Link:
    id: str
    host: str
    client: str
    stage: str
    created: float
    counters: dict[str, int] = field(default_factory=dict)


class Relay:
    """Serve a single loopback listener. Tests can use an ephemeral in-memory registry."""

    def __init__(
        self, *, devices: Path | None = None, port: int = 0, heartbeat: float = 25.0
    ) -> None:
        self.heartbeat = heartbeat
        self.port = port
        self._registry = Registry(devices)
        self._window = time.monotonic()
        self._bytes = 0
        self._peers: dict[str, Peer] = {}
        self._links: dict[str, Link] = {}
        self._server: Server | None = None
        self._beat: asyncio.Task[None] | None = None

    @property
    def url(self) -> str:
        return f"ws://{HOST}:{self.port}{LINK_PATH}"

    async def start(self) -> None:
        """Listen on loopback; after a stop, on the same port."""
        if not ip_address(HOST).is_loopback:
            raise ValueError("The relay requires a loopback address")
        await self._registry.load()
        self._server = await serve(
            self._accept,
            HOST,
            self.port,
            process_request=_request,
            # Only the native client and DQX connect. Browser pages have an Origin.
            origins=[None],
            open_timeout=5,
            close_timeout=1,
            max_size=MAX_RELAY_FRAME,
            max_queue=4,
            compression=None,
            ping_interval=None,
        )
        self.port = self._server.sockets[0].getsockname()[1]
        self._beat = asyncio.create_task(self._heartbeat())

    async def stop(self) -> None:
        """Close every socket and stop listening. Known devices and tokens are kept."""
        if self._beat is not None:
            self._beat.cancel()
            await asyncio.gather(self._beat, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def online(self, device: str) -> bool:
        return device in self._peers

    async def _accept(self, socket: ServerConnection) -> None:
        peer: Peer | None = None
        window, frames, sizes = time.monotonic(), 0, 0
        try:
            while True:
                if peer is None:
                    async with asyncio.timeout(5):
                        raw = await socket.recv()
                else:
                    raw = await socket.recv()
                    if self._peers.get(peer.id) is not peer:
                        return
                frame: Frame | None = None
                try:
                    if not isinstance(raw, str):
                        raise LinkError("INVALID_MESSAGE")
                    now = time.monotonic()
                    if now - window >= 1:
                        window, frames, sizes = now, 0, 0
                    size = len(raw.encode())
                    frames, sizes = frames + 1, sizes + size
                    # All traffic comes through the same loopback endpoint.
                    if now - self._window >= 3600:
                        self._window, self._bytes = now, 0
                    self._bytes += size
                    if (
                        frames > MAX_FRAMES_PER_SECOND
                        or sizes > MAX_BYTES_PER_SECOND
                        or self._bytes > MAX_BYTES_PER_HOUR
                    ):
                        raise LinkError("RATE_LIMITED")
                    frame = parse_control(raw)
                    if frame.type != "relay" and size > MAX_CONTROL_FRAME:
                        raise LinkError("INVALID_MESSAGE")
                    if peer is None:
                        peer = await self._hello(socket, frame)
                        continue
                    self._handle(peer, frame, raw)
                except (LinkError, FrameError, UnicodeError) as error:
                    code = (
                        error.code
                        if isinstance(error, LinkError)
                        else "INVALID_MESSAGE"
                    )
                    if self._fault(peer, frame, code):
                        continue
                    if peer is None:
                        await socket.send(_error(code, retryable=False))
                        await socket.close(4001, code)
                    else:
                        self._send(peer, _error(code, retryable=False))
                        self._disconnect(peer.id, code)
                    return
        except TimeoutError:
            await socket.close(4001, "AUTH_REQUIRED")
        except ConnectionClosed:
            return
        finally:
            if peer is not None:
                if self._peers.get(peer.id) is peer:
                    self._disconnect(peer.id, "CONNECTION_FAILED")
                if peer.writer is not None:
                    await peer.writer

    def _fault(self, peer: Peer | None, frame: Frame | None, code: str) -> bool:
        """Contain a fault to its connection when the frame names one, as the gateway does."""
        connection = frame.payload.get("connectionId") if frame is not None else None
        if peer is None or not isinstance(connection, str) or code == "RATE_LIMITED":
            return False
        link = self._links.get(connection)
        if link is not None and peer.id in (link.host, link.client):
            self._drop(link, code)
        else:
            self._send(peer, _error(code, connectionId=connection, retryable=False))
        return True

    async def _hello(self, socket: ServerConnection, frame: Frame) -> Peer:
        if frame.type != "hello":
            raise LinkError("AUTH_REQUIRED")
        p = frame.payload
        role, id, key, token = (
            p.get("role"),
            p.get("deviceId"),
            p.get("identityKey"),
            p.get("accessToken"),
        )
        protocols, capabilities = p.get("protocols"), p.get("capabilities")
        if (
            role not in ("host", "client")
            or not isinstance(id, str)
            or not isinstance(key, str)
            or not isinstance(token, str)
            or not 32 <= len(token) <= 256
            or not isinstance(protocols, list)
            or not isinstance(capabilities, list)
            or not all(isinstance(item, str) for item in capabilities)
        ):
            raise LinkError("AUTH_INVALID")
        try:
            derived = device_id(unb64u(key))
        except ValueError:
            derived = None
        if derived != id:
            raise LinkError("AUTH_INVALID")
        if VERSION not in protocols:
            raise LinkError("UNSUPPORTED_VERSION")
        try:
            await self._registry.admit(id, role, key, token)
        except OSError as error:
            logging.getLogger(__name__).error(
                "Cannot save relay registry: %s", type(error).__name__
            )
            raise LinkError("REGISTRY_UNAVAILABLE") from error
        self._disconnect(id, "CONNECTION_REPLACED")
        peer = Peer(socket, id, role, key, capabilities, time.monotonic())
        peer.writer = asyncio.create_task(self._write(peer))
        self._peers[id] = peer
        self._send(
            peer,
            control(
                "hello.ack",
                {
                    "protocol": VERSION,
                    "serverVersion": "dqx-link",
                    "connectionSessionId": str(uuid4()),
                    "heartbeatIntervalMs": int(self.heartbeat * 1000),
                    "maxControlFrameBytes": MAX_CONTROL_FRAME,
                    "maxRelayFrameBytes": MAX_RELAY_FRAME,
                    "capabilities": [RELAY_CAPABILITY]
                    if RELAY_CAPABILITY in capabilities
                    else [],
                },
            ),
        )
        return peer

    def _handle(self, peer: Peer, frame: Frame, raw: str) -> None:
        p = frame.payload
        if frame.type == "ping":
            self._send(peer, control("pong", {"nonce": p.get("nonce")}))
            return
        if frame.type == "pong":
            if peer.nonce is not None and p.get("nonce") == peer.nonce:
                peer.last_pong, peer.nonce = time.monotonic(), None
            return
        if frame.type == "connect.request":
            self._connect(peer, p)
            return
        connection = p.get("connectionId")
        link = self._links.get(connection) if isinstance(connection, str) else None
        if link is None or peer.id not in (link.host, link.client):
            raise LinkError("CONNECTION_NOT_FOUND")
        other = self._peers.get(link.client if peer.id == link.host else link.host)
        if other is None:
            raise LinkError("CONNECTION_FAILED")
        if frame.type == "connect.rejected":
            # The host may end a connection at any stage, for example a refused pairing.
            if peer.id != link.host:
                raise LinkError("INVALID_MESSAGE")
            del self._links[link.id]
            self._send(other, raw)
            return
        if frame.type != "connect.accepted" and p.get("targetDeviceId") != other.id:
            raise LinkError("CONNECTION_NOT_FOUND")
        step = p.get("step") if frame.type == "secure.handshake" else None
        if step is not None and type(step) is not int:
            raise LinkError("INVALID_MESSAGE")
        stage = STAGES.get((frame.type, peer.role, step, link.stage))
        if stage is None:
            raise LinkError("INVALID_MESSAGE")
        if frame.type == "secure.handshake" and not isinstance(p.get("data"), str):
            raise LinkError("INVALID_MESSAGE")
        if frame.type == "relay":
            counter = p.get("counter")
            if (
                type(counter) is not int
                or counter > (1 << 53) - 1
                or not isinstance(p.get("ciphertext"), str)
                or counter <= link.counters.get(peer.id, -1)
            ):
                raise LinkError("INVALID_MESSAGE")
            link.counters[peer.id] = counter
        link.stage = stage
        self._send(other, raw)

    def _connect(self, peer: Peer, request: dict[str, Any]) -> None:
        if peer.role != "client":
            raise LinkError("INVALID_MESSAGE")
        wanted = request.get("hostDeviceId")
        host = self._peers.get(wanted) if isinstance(wanted, str) else None
        if host is None or host.role != "host":
            self._send(peer, _error("HOST_OFFLINE", retryable=True))
            return
        if (
            RELAY_CAPABILITY not in peer.capabilities
            or RELAY_CAPABILITY not in host.capabilities
        ):
            raise LinkError("CAPABILITY_NOT_SUPPORTED")
        for old in [link for link in self._links.values() if link.client == peer.id]:
            self._drop(old, "CONNECTION_REPLACED")
        link = Link(str(uuid4()), host.id, peer.id, "pending", time.monotonic())
        self._links[link.id] = link
        self._send(
            host,
            control(
                "connect.incoming",
                {
                    "connectionId": link.id,
                    "clientDeviceId": peer.id,
                    "clientIdentityKey": peer.key,
                },
            ),
        )

    def _drop(self, link: Link, code: str) -> None:
        if self._links.pop(link.id, None) is None:
            return
        for id in (link.host, link.client):
            peer = self._peers.get(id)
            if peer is not None:
                self._send(peer, _error(code, connectionId=link.id, retryable=True))

    def _disconnect(self, id: str, code: str) -> None:
        peer = self._peers.pop(id, None)
        for link in [
            link for link in self._links.values() if id in (link.host, link.client)
        ]:
            self._drop(link, code)
        if peer is not None:
            peer.outgoing.put_nowait(None)

    def _send(self, peer: Peer, text: str) -> None:
        # Frames to one peer keep their order, so one writer task sends them all.
        size = len(text.encode())
        if peer.queued + size > SLOW_CONSUMER_BYTES:
            self._disconnect(peer.id, "SLOW_CONSUMER")
            return
        peer.queued += size
        peer.outgoing.put_nowait(text)

    async def _write(self, peer: Peer) -> None:
        try:
            while (text := await peer.outgoing.get()) is not None:
                peer.queued -= len(text.encode())
                async with asyncio.timeout(5):
                    await peer.socket.send(text)
            await peer.socket.close(4001, "CLOSED")
        except TimeoutError:
            await peer.socket.close(4001, "SLOW_CONSUMER")
        except ConnectionClosed:
            return

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat)
            now = time.monotonic()
            for peer in list(self._peers.values()):
                if now - peer.last_pong > 3 * self.heartbeat:
                    self._disconnect(peer.id, "CONNECTION_FAILED")
                    continue
                peer.nonce = str(uuid4())
                self._send(peer, control("ping", {"nonce": peer.nonce}))
            for link in list(self._links.values()):
                if link.stage != "ready" and now - link.created > LINK_SETUP:
                    self._drop(link, "CONNECTION_FAILED")


def _error(code: str, **extra: object) -> str:
    return control("error", {"code": code, "message": code, **extra})


async def main(devices: Path, port: int) -> None:
    relay = Relay(devices=devices, port=port)
    stopped = asyncio.Event()
    on_stop(stopped.set)
    await relay.start()
    try:
        print(relay.url, flush=True)
        await stopped.wait()
    finally:
        await relay.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--devices", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18795)
    options = parser.parse_args()
    asyncio.run(main(options.devices, options.port))
