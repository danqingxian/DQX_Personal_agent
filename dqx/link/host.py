"""DQX's end of the link: it keeps one socket to the relay and answers every paired
device as the Noise responder."""

import logging
import random
from collections.abc import Callable
from typing import Any

from cryptography.exceptions import InvalidTag

from .frames import Frame, FrameError, control
from .keys import Identity, device_id, unb64u
from .noise import HandshakeError, NoiseIK, prologue
from .pairing import Pairing, decode_hello, encode_hello
from .relay import (
    ENDINGS,
    HANDSHAKE,
    Clock,
    Offline,
    RelayClosed,
    Session,
    SystemClock,
    reconnect,
)
from .tunnel import Handler, RemoteError, Tunnel

__all__ = ["Host", "Offline", "RemoteError"]

MAX_TUNNELS = 16

log = logging.getLogger(__name__)


class Host:
    """Accepts devices through the relay, and calls them or answers their calls."""

    def __init__(
        self,
        url: str,
        identity: Identity,
        token: str,
        pairing: Pairing,
        handle: Handler,
        on_status: Callable[[str, bool], None],
        *,
        name: str,
        retry: tuple[float, float] = (1, 60),
        clock: Clock | None = None,
    ) -> None:
        """`on_status(device, online)` fires when a device's tunnel becomes ready or ends."""
        self._url = url
        self._identity = identity
        self._id = device_id(identity.public)
        self._token = token
        self._pairing = pairing
        self._handle = handle
        self._on_status = on_status
        self._name = name
        self._retry = retry
        self._clock = clock or SystemClock()
        self._session: Session | None = None
        self._tunnels: dict[str, Tunnel] = {}
        self._ready: dict[str, Tunnel] = {}

    async def run(self) -> None:
        """Stay connected to the relay until cancelled."""
        await reconnect(self._attempt, self._retry, self._clock, random.random)

    def online(self, device: str) -> bool:
        """Whether the device has a ready tunnel."""
        return device in self._ready

    async def call(
        self,
        device: str,
        method: str,
        params: dict[str, Any],
        timeout: float,  # noqa: ASYNC109 - every call over the link must name its bound
    ) -> dict[str, Any]:
        """Call `method` on a device. Raises Offline when it has no ready tunnel or the
        tunnel closes before the answer."""
        tunnel = self._ready.get(device)
        if tunnel is None:
            raise Offline(f"{device} is not connected")
        return await tunnel.call(method, params, timeout)

    def drop(self, device: str) -> None:
        """Close the device's tunnels now, for revocation. Whether it may come back is the
        Pairing's answer when it reconnects."""
        for tunnel in [t for t in self._tunnels.values() if t.peer == device]:
            self._reject(tunnel, "DEVICE_REVOKED")

    async def _attempt(self) -> bool:
        reached = False
        try:
            async with Session.open(
                self._url, self._identity, self._token, "host", self._clock, self._frame
            ) as session:
                reached = True
                self._session = session
                log.info("DQX's link is connected to the relay")
                await session.run()
        except ENDINGS as error:
            log.warning("DQX's link to the relay ended: %s", error)
        finally:
            self._session = None
            for tunnel in list(self._tunnels.values()):
                self._close(tunnel)
        return reached

    def _frame(self, frame: Frame) -> None:
        payload = frame.payload
        if frame.type == "connect.incoming":
            self._incoming(payload)
            return
        connection = payload.get("connectionId")
        tunnel = self._tunnels.get(connection) if isinstance(connection, str) else None
        if frame.type == "error":
            if not isinstance(connection, str):
                raise RelayClosed(f"The relay reported {payload.get('code')}")
            if tunnel is not None:
                self._close(tunnel)
            return
        if frame.type not in ("secure.handshake", "relay") or tunnel is None:
            return
        if payload.get("targetDeviceId") != self._id:
            self._reject(tunnel, "INVALID_MESSAGE")
        elif frame.type == "secure.handshake":
            tunnel.spawn(self._handshake(tunnel, payload))
        else:
            try:
                tunnel.receive(payload)
            except (FrameError, InvalidTag, ValueError) as error:
                log.warning("Dropping %s's tunnel: %s", tunnel.peer, error)
                self._reject(tunnel, "INVALID_MESSAGE")

    def _incoming(self, payload: dict[str, Any]) -> None:
        connection, device = payload.get("connectionId"), payload.get("clientDeviceId")
        if not isinstance(connection, str) or not connection or self._session is None:
            return
        key = _key(payload.get("clientIdentityKey"))
        if (
            key is None
            or not isinstance(device, str)
            or device_id(key) != device
            or connection in self._tunnels
        ):
            self._send_reject(connection, "INVALID_MESSAGE")
        elif len(self._tunnels) >= MAX_TUNNELS:
            self._send_reject(connection, "HOST_BUSY")
        elif not self._pairing.admits(device, key):
            self._send_reject(connection, "NOT_PAIRED")
        else:
            noise = NoiseIK(
                initiator=False,
                static=self._identity,
                remote=key,
                prologue=prologue(connection, self._id, device),
            )
            tunnel = Tunnel(
                self._session, connection, device, key, noise, self._handle, self._clock
            )
            self._tunnels[connection] = tunnel
            tunnel.spawn(self._expire(tunnel))
            self._session.send(
                control("connect.accepted", {"connectionId": connection})
            )

    async def _handshake(self, tunnel: Tunnel, payload: dict[str, Any]) -> None:
        step, data = payload.get("step"), payload.get("data")
        try:
            if step != 1 or not isinstance(data, str):
                raise FrameError("The handshake is not step 1")
            tunnel.advance("handshake")
        except FrameError:
            self._reject(tunnel, "INVALID_MESSAGE")
            return
        try:
            hello = decode_hello(tunnel.noise.read(unb64u(data)))
        except (HandshakeError, ValueError, TypeError) as error:
            log.warning("Handshake from %s failed: %s", tunnel.peer, error)
            self._reject(tunnel, "HANDSHAKE_FAILED")
            return
        try:
            allowed = await self._pairing.authorize(tunnel.peer, tunnel.key, hello)
        except Exception:
            # One device's pairing check must not take down every other tunnel.
            log.exception("Authorizing %s failed", tunnel.peer)
            self._reject(tunnel, "HANDSHAKE_FAILED")
            return
        if tunnel.closed:
            return
        if not allowed:
            self._reject(tunnel, "NOT_PAIRED")
            return
        # Queued before the tunnel counts as ready, so the relay sees step 2 before any call.
        tunnel.handshake(2, tunnel.noise.write(encode_hello({"name": self._name})))
        tunnel.advance("ready")
        previous = self._ready.get(tunnel.peer)
        self._ready[tunnel.peer] = tunnel
        if previous is not None:
            self._tunnels.pop(previous.connection, None)
            previous.close()
        self._on_status(tunnel.peer, True)

    async def _expire(self, tunnel: Tunnel) -> None:
        await self._clock.sleep(HANDSHAKE)
        if not tunnel.ready:
            self._reject(tunnel, "HANDSHAKE_TIMEOUT")

    def _reject(self, tunnel: Tunnel, code: str) -> None:
        if self._tunnels.get(tunnel.connection) is tunnel:
            self._send_reject(tunnel.connection, code)
        self._close(tunnel)

    def _send_reject(self, connection: str, code: str) -> None:
        if self._session is not None:
            self._session.send(
                control(
                    "connect.rejected",
                    {"connectionId": connection, "code": code, "message": code},
                )
            )

    def _close(self, tunnel: Tunnel) -> None:
        if self._tunnels.get(tunnel.connection) is tunnel:
            del self._tunnels[tunnel.connection]
        tunnel.close()
        if self._ready.get(tunnel.peer) is tunnel:
            del self._ready[tunnel.peer]
            self._on_status(tunnel.peer, False)


def _key(value: object) -> bytes | None:
    if not isinstance(value, str):
        return None
    try:
        key = unb64u(value)
    except ValueError:
        return None
    return key if len(key) == 32 else None
