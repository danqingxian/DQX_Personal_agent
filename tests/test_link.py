import asyncio
import hashlib
import logging
import random
import secrets
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import pytest

from dqx.link.device import Device
from dqx.link.frames import Frame
from dqx.link.host import Host
from dqx.link.keys import Identity, b64u, device_id, generate
from dqx.link.relay import Clock, Offline
from dqx.link.server import MAX_BYTES_PER_SECOND, MAX_FRAMES_PER_SECOND, Peer, Relay
from dqx.link.tunnel import Handler, RemoteError
from tests.fake_link import FakeClock, Paired

FAST = (0.05, 0.2)


async def echo(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"peer": peer, "method": method, "params": params}


class Ends:
    """DQX's Host and one Mac's Device on a relay, with every status they reported."""

    def __init__(
        self,
        relay: Relay,
        paired: Paired,
        *,
        code: str | None,
        host_handle: Handler = echo,
        device_handle: Handler = echo,
        clock: Clock | None = None,
        retry: tuple[float, float] = FAST,
        mac: Identity | None = None,
    ) -> None:
        self.dqx, self.mac = generate(), mac or generate()
        # The relay ties a device id to the token of its first hello, as the Mac's file does.
        self.mac_token = b64u(secrets.token_bytes(32))
        self.dqx_id, self.mac_id = (
            device_id(self.dqx.public),
            device_id(self.mac.public),
        )
        self.host_seen: list[tuple[str, bool]] = []
        self.device_seen: list[str] = []
        self.host = Host(
            relay.url,
            self.dqx,
            b64u(secrets.token_bytes(32)),
            paired,
            host_handle,
            self.host_status,
            name="dqx",
            retry=retry,
            clock=clock,
        )
        self.device = self.another_device(
            relay,
            code,
            handle=device_handle,
            clock=clock,
            retry=retry,
            mac=self.mac,
            seen=self.device_seen,
        )

    def another_device(
        self,
        relay: Relay,
        code: str | None,
        *,
        handle: Handler = echo,
        clock: Clock | None = None,
        retry: tuple[float, float] = FAST,
        mac: Identity | None = None,
        seen: list[str] | None = None,
    ) -> Device:
        """A Device for this host; its statuses go to `seen`."""
        return Device(
            relay.url,
            mac or generate(),
            self.mac_token if mac is self.mac else b64u(secrets.token_bytes(32)),
            self.dqx_id,
            self.dqx.public,
            handle,
            (seen if seen is not None else []).append,
            name="MacBook",
            code=code,
            retry=retry,
            clock=clock,
        )

    def host_status(self, device: str, online: bool) -> None:
        self.host_seen.append((device, online))

    def online(self) -> bool:
        return self.host.online(self.mac_id) and self.device_seen[-1:] == ["online"]


@pytest.fixture
async def relay() -> AsyncIterator[Relay]:
    relay = Relay()
    await relay.start()
    yield relay
    await relay.stop()


@asynccontextmanager
async def running(
    *work: Coroutine[Any, Any, None],
) -> AsyncIterator[list[asyncio.Task[None]]]:
    tasks = [asyncio.create_task(item) for item in work]
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        for outcome in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(outcome, Exception):
                raise outcome


async def until(check: Callable[[], bool]) -> None:
    """Wait for state that sockets change; no event marks it."""
    while True:
        if check():
            return
        await asyncio.sleep(0.01)


async def drive(clock: FakeClock, check: Callable[[], bool], step: float) -> None:
    """Move the fake clock on in steps, letting real I/O run in between, until `check`."""
    while not check():
        clock.advance(step)
        await asyncio.sleep(0.01)


async def test_pairing_then_calls_both_ways(relay: Relay) -> None:
    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code)
    async with asyncio.timeout(10), running(ends.host.run(), ends.device.run()):
        await until(ends.online)
        assert paired.keys == {ends.mac_id: ends.mac.public}
        assert paired.names == {ends.mac_id: "MacBook"} and not paired.code.is_open()
        hello = await ends.device.call("computer.hello", {"manifest": {"v": 1}}, 5)
        assert hello == {
            "peer": ends.mac_id,
            "method": "computer.hello",
            "params": {"manifest": {"v": 1}},
        }
        work = await ends.host.call(ends.mac_id, "work.get", {"id": "w1"}, 5)
        assert work == {
            "peer": ends.dqx_id,
            "method": "work.get",
            "params": {"id": "w1"},
        }
        many = await asyncio.gather(
            *(ends.device.call("up", {"n": n}, 5) for n in range(10)),
            *(ends.host.call(ends.mac_id, "down", {"n": n}, 5) for n in range(10)),
        )
        assert [answer["params"]["n"] for answer in many] == [*range(10), *range(10)]
        assert ends.device_seen == ["connecting", "online"]
        assert ends.host_seen == [(ends.mac_id, True)]


async def test_dqx_may_call_the_moment_the_handshake_ends(relay: Relay) -> None:
    first: list[asyncio.Task[dict[str, Any]]] = []

    class Eager(Ends):
        def host_status(self, device: str, online: bool) -> None:
            super().host_status(device, online)
            if online and not first:
                first.append(
                    asyncio.create_task(self.host.call(device, "work.get", {}, 5))
                )

    paired = Paired()
    code, _ = paired.code.open()
    ends = Eager(relay, paired, code=code)
    async with asyncio.timeout(10), running(ends.host.run(), ends.device.run()):
        await until(lambda: bool(first))
        assert (await first[0])["peer"] == ends.dqx_id
        assert ends.device_seen == ["connecting", "online"]


async def test_ten_mib_message_paced_under_the_relays_limits(
    relay: Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[tuple[float, int]] = []
    handle = relay._handle

    def measure(peer: Peer, frame: Frame, raw: str) -> None:
        if peer.role == "client":
            received.append((time.monotonic(), len(raw.encode())))
        handle(peer, frame, raw)

    monkeypatch.setattr(relay, "_handle", measure)

    async def digest(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        blob = params["blob"].encode()
        return {"size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}

    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, host_handle=digest)
    blob = secrets.token_hex(5 * 1024 * 1024)
    async with asyncio.timeout(30), running(ends.host.run(), ends.device.run()):
        await until(ends.online)
        answer = await ends.device.call("archive", {"blob": blob}, 25)
    assert answer == {
        "size": len(blob),
        "sha256": hashlib.sha256(blob.encode()).hexdigest(),
    }
    assert received
    for start, _ in received:
        window = [size for at, size in received if start <= at < start + 1]
        assert len(window) < MAX_FRAMES_PER_SECOND
        assert sum(window) < MAX_BYTES_PER_SECOND * 0.65


async def test_a_wrong_code_is_refused_and_the_device_stops(relay: Relay) -> None:
    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code="not-the-code")
    async with (
        asyncio.timeout(10),
        running(ends.host.run(), ends.device.run()) as tasks,
    ):
        await tasks[1]
        assert ends.device_seen == ["connecting", "revoked"]
        assert paired.keys == {} and paired.code.is_open()
        async with running(ends.another_device(relay, code).run()):
            await until(lambda: len(paired.keys) == 1)
        late: list[str] = []
        await ends.another_device(relay, code, seen=late).run()
        assert late == ["connecting", "revoked"] and len(paired.keys) == 1


async def test_five_wrong_codes_close_it_and_an_expired_code_is_refused(
    relay: Relay,
) -> None:
    now = [0.0]
    paired = Paired(lambda: now[0])
    code, expires = paired.code.open()
    ends = Ends(relay, paired, code=None)
    async with asyncio.timeout(10), running(ends.host.run()):
        for _ in range(5):
            assert paired.code.is_open()
            await ends.another_device(relay, "guess").run()
        assert not paired.code.is_open()
        refused: list[str] = []
        await ends.another_device(relay, code, seen=refused).run()
        assert refused == ["connecting", "revoked"]
        code, expires = paired.code.open()
        now[0] = expires
        await ends.another_device(relay, code).run()
        assert paired.keys == {}


async def test_a_revoked_device_is_dropped_and_stays_refused(relay: Relay) -> None:
    held = asyncio.Event()

    async def hold(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        held.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, device_handle=hold)
    async with (
        asyncio.timeout(10),
        running(ends.host.run(), ends.device.run()) as tasks,
    ):
        await until(ends.online)
        pending = asyncio.create_task(ends.host.call(ends.mac_id, "work.start", {}, 5))
        await held.wait()
        paired.revoke(ends.mac_id)
        ends.host.drop(ends.mac_id)
        with pytest.raises(Offline):
            await pending
        assert not ends.host.online(ends.mac_id)
        await tasks[1]
        assert ends.device_seen == ["connecting", "online", "offline", "revoked"]
        assert ends.host_seen == [(ends.mac_id, True), (ends.mac_id, False)]
        fresh, _ = paired.code.open()
        await ends.another_device(
            relay, fresh, mac=ends.mac, seen=ends.device_seen
        ).run()
        assert ends.device_seen[-1] == "revoked" and paired.code.is_open()
        with pytest.raises(Offline):
            await ends.host.call(ends.mac_id, "work.get", {}, 1)


async def test_pending_calls_raise_offline_and_both_ends_return_after_a_relay_restart(
    relay: Relay,
) -> None:
    async def hold(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "hold":
            await asyncio.Event().wait()
        return {"method": method}

    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, host_handle=hold, device_handle=hold)
    async with asyncio.timeout(10), running(ends.host.run(), ends.device.run()):
        await until(ends.online)
        up = asyncio.create_task(ends.device.call("hold", {}, 5))
        down = asyncio.create_task(ends.host.call(ends.mac_id, "hold", {}, 5))
        await asyncio.sleep(0.1)
        await relay.stop()
        for pending in (up, down):
            with pytest.raises(Offline):
                await pending
        await until(lambda: ends.device_seen[-1] == "offline")
        with pytest.raises(Offline):
            await ends.device.call("ping", {}, 1)
        await relay.start()
        await until(ends.online)
        assert await ends.device.call("after", {}, 5) == {"method": "after"}
        assert await ends.host.call(ends.mac_id, "after", {}, 5) == {"method": "after"}
        assert ends.device_seen == ["connecting", "online", "offline", "online"]


async def test_a_device_that_arrives_first_waits_for_dqx(relay: Relay) -> None:
    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code)
    async with asyncio.timeout(10), running(ends.device.run()):
        await until(lambda: relay.online(ends.mac_id))
        await asyncio.sleep(0.3)
        assert ends.device_seen == ["connecting"]
        async with running(ends.host.run()):
            await until(ends.online)


async def test_errors_and_timeouts_come_back_to_the_caller(
    relay: Relay, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "conflict":
            raise RemoteError("CONFLICT", "Same id, different params")
        if method == "slow":
            await asyncio.sleep(10)
        if method == "broken":
            raise RuntimeError("a bug on the Mac")
        if method == "unserialisable":
            return {"when": object()}
        return {}

    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, device_handle=fail)
    async with asyncio.timeout(10), running(ends.host.run(), ends.device.run()):
        await until(ends.online)
        with pytest.raises(RemoteError) as conflict:
            await ends.host.call(ends.mac_id, "conflict", {}, 5)
        assert (
            conflict.value.code == "CONFLICT"
            and str(conflict.value) == "Same id, different params"
        )
        with caplog.at_level(logging.ERROR), pytest.raises(RemoteError) as broken:
            await ends.host.call(ends.mac_id, "broken", {}, 5)
        assert broken.value.code == "INTERNAL" and "a bug on the Mac" in caplog.text
        with pytest.raises(RemoteError) as unserialisable:
            await ends.host.call(ends.mac_id, "unserialisable", {}, 5)
        assert unserialisable.value.code == "INTERNAL"
        with pytest.raises(TimeoutError):
            await ends.host.call(ends.mac_id, "slow", {}, 0.1)
        assert await ends.host.call(ends.mac_id, "fine", {}, 5) == {}


@pytest.fixture
def steady(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jitter at its midpoint, so fake-clock tests always wait exactly 1, 2, 4… 60 s."""
    monkeypatch.setattr(random, "random", lambda: 0.5)


@pytest.mark.usefixtures("steady")
async def test_silence_for_75_s_reconnects_both_ends() -> None:
    class SilentRelay(Relay):
        silent = False

        def _send(self, peer: Peer, text: str) -> None:
            if self.silent:
                peer.last_pong = time.monotonic()
            else:
                super()._send(peer, text)

    relay = SilentRelay(heartbeat=0.1)
    await relay.start()
    clock = FakeClock()
    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, clock=clock, retry=(1, 60))
    try:
        async with asyncio.timeout(15), running(ends.host.run(), ends.device.run()):
            await drive(clock, ends.online, step=0.5)
            relay.silent = True
            for _ in range(14):
                clock.advance(5)
                await asyncio.sleep(0.01)
            assert ends.online()
            await drive(clock, lambda: ends.device_seen[-1] == "offline", step=1)
            await until(lambda: not ends.host.online(ends.mac_id))
            relay.silent = False
            await drive(clock, ends.online, step=0.5)
            assert await ends.device.call("back", {}, 5) == {
                "peer": ends.mac_id,
                "method": "back",
                "params": {},
            }
            assert ends.device_seen == ["connecting", "online", "offline", "online"]
    finally:
        await relay.stop()


@pytest.mark.usefixtures("steady")
async def test_both_ends_return_within_the_longest_wait_after_600_s_down() -> None:
    relay = Relay(heartbeat=0.1)
    await relay.start()
    clock = FakeClock()
    paired = Paired()
    code, _ = paired.code.open()
    ends = Ends(relay, paired, code=code, clock=clock, retry=(1, 60))
    try:
        async with asyncio.timeout(20), running(ends.host.run(), ends.device.run()):
            await drive(clock, ends.online, step=0.5)
            await relay.stop()
            await until(lambda: ends.device_seen[-1] == "offline")
            down = clock.time
            while clock.time < down + 600:
                clock.advance(5)
                await asyncio.sleep(0.005)
            await relay.start()
            back = clock.time
            await drive(clock, ends.online, step=1)
            assert clock.time - back <= 60 * 1.2 + 5
    finally:
        await relay.stop()
