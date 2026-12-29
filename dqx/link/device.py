"""The Mac's end of the link: it asks the relay for DQX and opens the Noise handshake as
the initiator, holding DQX's key from the pairing URI."""

import asyncio
import logging
import random
from collections.abc import Callable
from typing import Any

from cryptography.exceptions import InvalidTag

from .frames import Frame, FrameError, control
from .keys import Identity, device_id, unb64u
from .noise import HandshakeError, NoiseIK, prologue
from .pairing import decode_hello, encode_hello
from .relay import (
    ENDINGS,
    HANDSHAKE,
    Clock,
    Offline,
    RelayClosed,
    Session,
    SystemClock,
    reconnect,
    within,
)
from .tunnel import Handler, RemoteError, Tunnel

__all__ = ["Device", "Offline", "RemoteError"]

log = logging.getLogger(__name__)


class _Revoked(Exception):
    """The host refused this identity."""


class Device:
    """Keeps one tunnel to the host, and calls it or answers its calls.

    Status is `connecting` until the first tunnel is ready, then `online` or `offline` as
    tunnels open and end, and finally `revoked` when the host answers NOT_PAIRED: the device
    was revoked, or its pairing code was wrong, expired or used. `run()` returns after
    `revoked`; retrying could only burn the code's tries."""

    def __init__(
        self,
        url: str,
        identity: Identity,
        token: str,
        host: str,
        host_key: bytes,
        handle: Handler,
        on_status: Callable[[str], None],
        *,
        name: str,
        code: str | None = None,
        retry: tuple[float, float] = (1, 60),
        clock: Clock | None = None,
    ) -> None:
        """`code` is the pairing code, sent until the first handshake succeeds."""
        if device_id(host_key) != host:
            raise ValueError("The host key does not match the host id")
        self._url = url
        self._identity = identity
        self._id = device_id(identity.public)
        self._token = token
        self._host = host
        self._host_key = host_key
        self._handle = handle
        self._on_status = on_status
        self._name = name
        self._code = code
        self._retry = retry
        self._clock = clock or SystemClock()
        self._status = ""
        self._tunnel: Tunnel | None = None
        self._frames: asyncio.Queue[Frame] = asyncio.Queue()
        # Connections this socket already finished; the relay may still report them ending.
        self._finished: set[str] = set()

    async def run(self) -> None:
        """Stay connected to the host until cancelled or revoked."""
        self._set("connecting")
        try:
            await reconnect(self._attempt, self._retry, self._clock, random.random)
        except _Revoked:
            self._set("revoked")

    async def call(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,  # noqa: ASYNC109 - every call over the link must name its bound
    ) -> dict[str, Any]:
        """Call `method` on the host. Raises Offline when the tunnel is not ready or closes
        before the answer."""
        tunnel = self._tunnel
        if tunnel is None or not tunnel.ready:
            raise Offline("The host is not connected")
        return await tunnel.call(method, params, timeout)

    async def _attempt(self) -> bool:
        reached = False
        self._frames = asyncio.Queue()
        self._finished = set()
        try:
            async with Session.open(
                self._url,
                self._identity,
                self._token,
                "client",
                self._clock,
                self._frame,
            ) as session:
                reached = True
                await session.run(self._connect(session))
        except ENDINGS as error:
            log.info("The link to the relay ended: %s", error)
        finally:
            self._end_tunnel()
        return reached

    def _frame(self, frame: Frame) -> None:
        if frame.type not in ("relay", "secure.handshake"):
            self._frames.put_nowait(frame)
            return
        tunnel = self._tunnel
        payload = frame.payload
        if (
            tunnel is None
            or payload.get("connectionId") != tunnel.connection
            or payload.get("targetDeviceId") != self._id
        ):
            return
        if frame.type == "secure.handshake":
            # Finished here, in the read loop, because the host may send a call right behind
            # its last handshake message and that call must find the tunnel ready.
            self._finish(tunnel, payload)
            self._frames.put_nowait(frame)
            return
        try:
            tunnel.receive(payload)
        except (InvalidTag, ValueError) as error:
            raise FrameError(f"The host's tunnel broke: {error}") from error

    def _finish(self, tunnel: Tunnel, payload: dict[str, Any]) -> None:
        data = payload.get("data")
        if payload.get("step") != 2 or not isinstance(data, str):
            raise FrameError("The host's handshake is not step 2")
        try:
            decode_hello(tunnel.noise.read(unb64u(data)))
        except (HandshakeError, ValueError, TypeError) as error:
            raise FrameError(f"The host's handshake failed: {error}") from error
        tunnel.advance("ready")
        self._code = None
        self._set("online")

    async def _connect(self, session: Session) -> None:
        """Ask the relay for the host, again and again, until revoked."""
        while True:
            session.send(control("connect.request", {"hostDeviceId": self._host}))
            frame = await self._next(None)
            code = frame.payload.get("code")
            connection = frame.payload.get("connectionId")
            if frame.type == "connect.rejected" and code == "NOT_PAIRED":
                raise _Revoked()
            if frame.type == "error" and connection is None and code != "HOST_OFFLINE":
                raise RelayClosed(f"The relay reported {code}")
            if frame.type == "connect.accepted" and isinstance(connection, str):
                await self._handshake(session, connection)
            # DQX is offline or the tunnel ended; the relay never says when DQX is back.
            await self._clock.sleep(self._retry[0] * (0.8 + 0.4 * random.random()))

    async def _handshake(self, session: Session, connection: str) -> None:
        """Open the tunnel, and return once it ends."""
        noise = NoiseIK(
            initiator=True,
            static=self._identity,
            remote=self._host_key,
            prologue=prologue(connection, self._host, self._id),
        )
        tunnel = Tunnel(
            session,
            connection,
            self._host,
            self._host_key,
            noise,
            self._handle,
            self._clock,
        )
        self._tunnel = tunnel
        hello = {"name": self._name} | (
            {"pairingCode": self._code} if self._code else {}
        )
        try:
            tunnel.handshake(1, noise.write(encode_hello(hello)))
            tunnel.advance("handshake")
            frame = await within(self._clock, HANDSHAKE, self._next(connection))
            if tunnel.ready:
                frame = await self._next(connection)
            if (
                frame.type == "connect.rejected"
                and frame.payload.get("code") == "NOT_PAIRED"
            ):
                raise _Revoked()
        except TimeoutError:
            log.info("The host did not finish the handshake in %g s", HANDSHAKE)
        finally:
            self._end_tunnel()

    async def _next(self, connection: str | None) -> Frame:
        """The next frame about `connection`, or, before one is accepted, any frame that
        answers a connect.request."""
        while True:
            frame = await self._frames.get()
            about = frame.payload.get("connectionId")
            if about in self._finished:
                continue
            if connection is None or about is None or about == connection:
                return frame

    def _end_tunnel(self) -> None:
        tunnel, self._tunnel = self._tunnel, None
        if tunnel is not None:
            self._finished.add(tunnel.connection)
            tunnel.close()
        if self._status == "online":
            self._set("offline")

    def _set(self, status: str) -> None:
        if status != self._status:
            self._status = status
            self._on_status(status)
