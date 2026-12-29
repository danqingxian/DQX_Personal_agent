"""One end's control socket to the relay, and the loop that keeps it connected.

Both DQX and the Mac only dial out. The relay in server.py checks
hello, forwards frames between the two ends of a connection, pings every 25 s and
disconnects a socket that sends more than 8 MiB or 512 frames in a second.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from math import inf
from typing import Any, NoReturn, Protocol
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from .frames import (
    MAX_RELAY_FRAME,
    RELAY_CAPABILITY,
    VERSION,
    Frame,
    FrameError,
    control,
    parse_control,
)
from .keys import Identity, b64u, device_id

SILENCE = 75.0
HANDSHAKE = 15.0
# Half of what the relay allows, so control frames and timer jitter never reach its limit.
MAX_BYTES_PER_SECOND = 4 * 1024 * 1024
MAX_FRAMES_PER_SECOND = 256

log = logging.getLogger(__name__)


class Offline(Exception):
    """No ready tunnel, or it closed before the answer."""


class RelayClosed(Exception):
    """The relay ended or refused the connection, or stopped answering."""


class Clock(Protocol):
    """Monotonic time for retries, timeouts and the silence watchdog."""

    def now(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """The real monotonic clock."""

    def now(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


async def within[T](clock: Clock, seconds: float, work: Awaitable[T]) -> T:
    """The result of `work`, or TimeoutError once `seconds` pass on `clock`."""
    task = asyncio.ensure_future(work)
    timer = asyncio.ensure_future(clock.sleep(seconds))
    try:
        await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        timer.cancel()
        task.cancel()
    if task.done() and not task.cancelled():
        return task.result()
    raise TimeoutError(f"No answer within {seconds:g} s")


async def reconnect(
    attempt: Callable[[], Awaitable[bool]],
    retry: tuple[float, float],
    clock: Clock,
    random: Callable[[], float],
) -> NoReturn:
    """Run `attempt` forever. It returns whether it reached the relay; until it does, waits
    double from retry[0] to retry[1], each ±20% so a relay restart is not met by every
    device at once."""
    low, high = retry
    delay = low
    while True:
        if await attempt():
            delay = low
        await clock.sleep(delay * (0.8 + 0.4 * random()))
        delay = min(delay * 2, high)


class Pacer:
    """Space frames on one socket under MAX_FRAMES_PER_SECOND and MAX_BYTES_PER_SECOND.

    Each frame books the time it would take at the allowed rate, so in any one-second
    window the frames sent stay within the rate plus one frame."""

    def __init__(self) -> None:
        self._due = -inf

    def delay(self, now: float, size: int) -> float:
        """How long to wait before sending a frame of `size` bytes at `now`."""
        due = max(now, self._due)
        self._due = due + max(1 / MAX_FRAMES_PER_SECOND, size / MAX_BYTES_PER_SECOND)
        return due - now


type Job = Callable[[], Awaitable[None]]


class Session:
    """One open control socket: answers pings, writes frames in order at a paced rate,
    and gives up after SILENCE seconds without hearing from the relay."""

    def __init__(
        self, socket: ClientConnection, clock: Clock, on_frame: Callable[[Frame], None]
    ) -> None:
        self._socket = socket
        self._clock = clock
        self._on_frame = on_frame
        self._pacer = Pacer()
        self._jobs: asyncio.Queue[tuple[Job, asyncio.Future[None]]] = asyncio.Queue()
        self._heard = clock.now()
        self._closed = False

    @staticmethod
    @asynccontextmanager
    async def open(
        url: str,
        identity: Identity,
        token: str,
        role: str,
        clock: Clock,
        on_frame: Callable[[Frame], None],
    ) -> AsyncIterator["Session"]:
        """A session whose hello the relay has acknowledged."""
        if urlsplit(url).scheme not in ("ws", "wss"):
            raise ValueError("The relay URL must be ws:// or wss://")
        # proxy=None: the link dials the relay directly; a system SOCKS proxy would need
        # another package, and a loopback relay must never go through a proxy.
        async with connect(
            url,
            proxy=None,
            compression=None,
            max_size=MAX_RELAY_FRAME,
            ping_interval=None,
            open_timeout=HANDSHAKE,
            close_timeout=1,
        ) as socket:
            session = Session(socket, clock, on_frame)
            await session._hello(identity, token, role)
            try:
                yield session
            finally:
                session._close()

    async def _hello(self, identity: Identity, token: str, role: str) -> None:
        await self._socket.send(
            control(
                "hello",
                {
                    "role": role,
                    "deviceId": device_id(identity.public),
                    "identityKey": b64u(identity.public),
                    "accessToken": token,
                    "protocols": [VERSION],
                    "capabilities": [RELAY_CAPABILITY],
                },
            )
        )
        text = await within(self._clock, HANDSHAKE, self._socket.recv())
        if not isinstance(text, str):
            raise FrameError("The relay sent a binary frame")
        frame = parse_control(text)
        if frame.type == "error":
            raise RelayClosed(f"The relay refused hello: {frame.payload.get('code')}")
        if frame.type != "hello.ack" or frame.payload.get("protocol") != VERSION:
            raise FrameError("The relay did not acknowledge hello")
        capabilities = frame.payload.get("capabilities")
        if not isinstance(capabilities, list) or RELAY_CAPABILITY not in capabilities:
            raise RelayClosed("The relay does not forward frames")
        self._heard = self._clock.now()

    async def run(self, *work: Coroutine[Any, Any, None]) -> None:
        """Serve the socket, and `work` beside it, until one of them ends; raises why."""
        tasks = [
            asyncio.create_task(self._read()),
            asyncio.create_task(self._write()),
            asyncio.create_task(self._watch()),
            *(asyncio.create_task(item) for item in work),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)
        for task in done:
            task.result()
        raise RelayClosed("The relay connection ended")

    def send(self, text: str) -> asyncio.Future[None]:
        """Queue one control frame; the future settles once it is written."""
        return self.submit(lambda: self.put(text))

    def submit(self, job: Job) -> asyncio.Future[None]:
        """Queue work that writes frames; jobs run one at a time, in order.

        A caller that stops waiting does not stop the job, so a message is never cut off
        between encrypting a fragment and writing it."""
        done = asyncio.get_running_loop().create_future()
        if self._closed:
            done.set_exception(Offline("The relay connection is closed"))
        else:
            self._jobs.put_nowait((job, done))
        return done

    async def put(self, text: str) -> None:
        """Write one frame at the paced rate. Only jobs call this."""
        loop = asyncio.get_running_loop()
        delay = self._pacer.delay(loop.time(), len(text.encode()))
        if delay > 0:
            await asyncio.sleep(delay)
        await self._socket.send(text)

    async def _read(self) -> None:
        async for text in self._socket:
            if not isinstance(text, str):
                raise FrameError("The relay sent a binary frame")
            self._heard = self._clock.now()
            frame = parse_control(text)
            if frame.type == "ping":
                self.send(control("pong", frame.payload))
            elif frame.type != "pong":
                self._on_frame(frame)

    async def _write(self) -> None:
        while True:
            job, done = await self._jobs.get()
            try:
                await job()
            except Offline as error:
                # Only that job's tunnel closed; the socket is still good.
                _settle(done, error)
                continue
            except BaseException:
                _settle(done, Offline("The relay connection closed while writing"))
                raise
            _settle(done, None)

    async def _watch(self) -> None:
        while True:
            quiet = self._clock.now() - self._heard
            if quiet >= SILENCE:
                raise RelayClosed(f"The relay has been silent for {SILENCE:g} s")
            await self._clock.sleep(SILENCE - quiet)

    def _close(self) -> None:
        self._closed = True
        while not self._jobs.empty():
            _, done = self._jobs.get_nowait()
            _settle(done, Offline("The relay connection closed"))


def _settle(done: asyncio.Future[None], error: BaseException | None) -> None:
    # The caller may have stopped waiting, which cancels its future.
    if done.done():
        return
    if error is None:
        done.set_result(None)
    else:
        done.set_exception(error)
        # Nobody may be waiting any more; mark the failure as seen.
        done.exception()


# What ends one attempt and starts the next; anything else is a bug and ends `run()`.
ENDINGS = (OSError, TimeoutError, WebSocketException, RelayClosed, FrameError)
