"""In-memory pairing and a hand-driven clock for the link tests and `evals/link.py`."""

import asyncio
import time
from collections.abc import Callable

from dqx.link.pairing import PairingCode


class Paired:
    """The devices a host trusts, kept in memory the way DQX keeps them in events: a revoked
    device stays refused, even while a code is open."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self.code = PairingCode(now)
        self.keys: dict[str, bytes] = {}
        self.revoked: set[str] = set()
        self.names: dict[str, str] = {}

    def admits(self, device: str, key: bytes) -> bool:
        if device in self.revoked:
            return False
        return self.keys.get(device) == key or self.code.is_open()

    async def authorize(self, device: str, key: bytes, hello: dict[str, str]) -> bool:
        if device in self.revoked:
            return False
        if self.keys.get(device) == key:
            return True
        if not self.code.take(hello.get("pairingCode")):
            return False
        self.keys[device] = key
        self.names[device] = hello.get("name", "")
        return True

    def revoke(self, device: str) -> None:
        self.revoked.add(device)
        self.keys.pop(device, None)


class FakeClock:
    """Time moves only when a test advances it; sleepers wake when their time comes."""

    def __init__(self) -> None:
        self.time = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.time

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        wake: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.time + seconds, wake)
        self._sleepers.append(entry)
        try:
            await wake
        finally:
            if entry in self._sleepers:
                self._sleepers.remove(entry)

    def advance(self, seconds: float) -> None:
        self.time += seconds
        for when, wake in list(self._sleepers):
            if when <= self.time and not wake.done():
                wake.set_result(None)
