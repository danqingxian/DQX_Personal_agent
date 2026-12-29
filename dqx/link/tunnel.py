"""One encrypted tunnel to one peer over the relay: either side may call the other."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any
from uuid import uuid4

from .frames import (
    MAX_MESSAGE,
    Frame,
    FrameError,
    Joiner,
    Splitter,
    control,
    message,
    parse_message,
)
from .keys import b64u, unb64u
from .noise import NoiseIK
from .relay import Clock, Offline, Session, within

MAX_CALLS = 32
# A tunnel's stages: accepted by the host, handshake under way, ready for calls.
_STAGES = {"accepted": "handshake", "handshake": "ready"}

type Handler = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]
"""Answers a call: (peer device id, method, params) -> result. Raise RemoteError to
answer with an error code."""

log = logging.getLogger(__name__)


class RemoteError(Exception):
    """The other side answered a call with rpc.error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Tunnel:
    """A Noise session with one peer: DSBF fragments, relay counters, and pending calls."""

    def __init__(
        self,
        session: Session,
        connection: str,
        peer: str,
        key: bytes,
        noise: NoiseIK,
        handle: Handler,
        clock: Clock,
    ) -> None:
        self.connection = connection
        self.peer = peer
        self.key = key
        self.noise = noise
        self.stage = "accepted"
        self._session = session
        self._handle = handle
        self._clock = clock
        self._counter = 0
        self._last = -1
        self._splitter = Splitter()
        self._joiner = Joiner(clock.now)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def ready(self) -> bool:
        """Whether the handshake finished and the tunnel is still open."""
        return self.stage == "ready" and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    def advance(self, stage: str) -> None:
        """Move to the next stage; anything else is a peer out of order."""
        if _STAGES.get(self.stage) != stage:
            raise FrameError(f"A tunnel cannot go from {self.stage} to {stage}")
        self.stage = stage

    def handshake(self, step: int, data: bytes) -> None:
        """Queue a handshake message for the peer."""
        self._session.send(
            control(
                "secure.handshake",
                {
                    "connectionId": self.connection,
                    "targetDeviceId": self.peer,
                    "step": step,
                    "data": b64u(data),
                },
            )
        )

    def spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Run `work` for as long as the tunnel is open."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def call(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,  # noqa: ASYNC109 - every call over the link must name its bound
    ) -> dict[str, Any]:
        """Call `method` on the peer. Raises Offline if the tunnel closes before the answer,
        RemoteError if the peer answers with an error, TimeoutError after `timeout`."""
        if not self.ready:
            raise Offline("The tunnel is not ready")
        request = str(uuid4())
        answer: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request] = answer
        try:
            data = message("rpc.request", {"method": method, "params": params}, request)
            return await within(self._clock, timeout, self._ask(data, answer))
        finally:
            self._pending.pop(request, None)
            # close() fails the answer even while the request is still being sent; the
            # caller then sees the send's Offline instead, so mark this one as seen.
            if answer.done() and not answer.cancelled():
                answer.exception()

    async def _ask(
        self, data: bytes, answer: asyncio.Future[dict[str, Any]]
    ) -> dict[str, Any]:
        await self.send(data)
        return await answer

    async def send(self, data: bytes) -> None:
        """Encrypt and send one message; returns once the relay socket has taken it."""
        if len(data) > MAX_MESSAGE:
            raise FrameError("A message is larger than 16 MiB")
        if self._closed:
            raise Offline("The tunnel is closed")
        await self._session.submit(lambda: self._write(data))

    async def _write(self, data: bytes) -> None:
        for fragment in self._splitter.split(data):
            if self._closed:
                raise Offline("The tunnel closed while sending")
            await self._session.put(
                control(
                    "relay",
                    {
                        "connectionId": self.connection,
                        "targetDeviceId": self.peer,
                        "counter": self._counter,
                        "ciphertext": b64u(self.noise.encrypt(fragment)),
                    },
                )
            )
            self._counter += 1

    def receive(self, payload: dict[str, Any]) -> None:
        """Take one relay frame from the peer. Raises FrameError or InvalidTag if the frame
        is out of order or altered; the owner then closes the tunnel."""
        counter, ciphertext = payload.get("counter"), payload.get("ciphertext")
        if (
            not self.ready
            or type(counter) is not int
            or counter <= self._last
            or not isinstance(ciphertext, str)
        ):
            raise FrameError("A relay frame is out of order")
        self._last = counter
        data = self._joiner.join(self.noise.decrypt(unb64u(ciphertext)))
        if data is None:
            return
        received = parse_message(data)
        if received.type == "rpc.request":
            self._serve(received)
        elif received.type in ("rpc.response", "rpc.error"):
            self._settle(received)
        # Neither endpoint sends the optional event message.

    def close(self) -> None:
        """Fail pending calls with Offline and stop the calls being served."""
        if self._closed:
            return
        self._closed = True
        for answer in self._pending.values():
            if not answer.done():
                answer.set_exception(Offline("The tunnel closed before the answer"))
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()

    def _settle(self, answer: Frame) -> None:
        request = answer.payload.get("requestId")
        pending = self._pending.get(request) if isinstance(request, str) else None
        # An answer that arrives after its call timed out has nobody waiting.
        if pending is None or pending.done():
            return
        if answer.type == "rpc.error":
            code, text = answer.payload.get("code"), answer.payload.get("message")
            pending.set_exception(RemoteError(str(code), str(text)))
            return
        result = answer.payload.get("result")
        if isinstance(result, dict):
            pending.set_result(result)
        else:
            pending.set_exception(
                RemoteError("INVALID_RESPONSE", "The result is not an object")
            )

    def _serve(self, request: Frame) -> None:
        if len(self._tasks) >= MAX_CALLS:
            self.spawn(
                self._reply(request.id, "RATE_LIMITED", "Too many calls at once")
            )
            return
        self.spawn(self._answer(request))

    async def _answer(self, request: Frame) -> None:
        method, params = request.payload.get("method"), request.payload.get("params")
        if not isinstance(method, str) or not method or not isinstance(params, dict):
            await self._reply(
                request.id, "INVALID_REQUEST", "A call needs a method and params"
            )
            return
        try:
            result = await self._handle(self.peer, method, params)
            data = message("rpc.response", {"requestId": request.id, "result": result})
        except RemoteError as error:
            await self._reply(request.id, error.code, str(error))
            return
        except Exception:
            # The caller waits for an answer: it gets the failure, and the traceback stays here.
            log.exception("The link handler failed on %s", method)
            await self._reply(
                request.id, "INTERNAL", "The call failed on the other side"
            )
            return
        if len(data) > MAX_MESSAGE:
            await self._reply(
                request.id, "TOO_LARGE", "The answer is larger than 16 MiB"
            )
            return
        await self._deliver(data)

    async def _reply(self, request: str, code: str, text: str) -> None:
        await self._deliver(
            message("rpc.error", {"requestId": request, "code": code, "message": text})
        )

    async def _deliver(self, data: bytes) -> None:
        try:
            await self.send(data)
        except Offline:
            # The tunnel closed under the answer; the caller's side reports Offline itself.
            return
