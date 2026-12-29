import asyncio
import json
import stat
from collections.abc import Awaitable, Callable
from itertools import pairwise
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from dqx.link.frames import (
    CHUNK,
    MAX_MESSAGE,
    FrameError,
    Joiner,
    Splitter,
    control,
    message,
    parse_control,
    parse_message,
)
from dqx.link.keys import b64u, derive, device_id, generate, load_or_create, unb64u
from dqx.link.noise import NoiseIK, prologue
from dqx.link.pairing import (
    CODE_MISSES,
    CODE_TTL,
    Offer,
    PairingCode,
    decode_hello,
    encode_hello,
    pairing_uri,
    parse_pairing_uri,
)
from dqx.link.relay import (
    MAX_BYTES_PER_SECOND,
    MAX_FRAMES_PER_SECOND,
    Offline,
    Pacer,
    Session,
    SystemClock,
    reconnect,
)
from dqx.link.server import MAX_BYTES_PER_SECOND as RELAY_BYTES
from dqx.link.server import MAX_FRAMES_PER_SECOND as RELAY_FRAMES
from dqx.link.tunnel import Tunnel


def test_identity_file_is_private_and_stable(tmp_path: Path) -> None:
    path = tmp_path / "computer" / "identity.json"
    identity, token = load_or_create(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(token) == 43 and len(unb64u(token)) == 32
    assert load_or_create(path) == (identity, token)
    assert derive(identity.private) == identity


def test_device_id_and_base64url() -> None:
    public = generate().public
    assert device_id(public).startswith("d-") and len(device_id(public)) == 24
    assert unb64u(b64u(b"\xff\xfe\x00")) == b"\xff\xfe\x00"
    for bad in ("a", "ab+c", "ab/c", "abc="):
        with pytest.raises(ValueError):
            unb64u(bad)
    with pytest.raises(ValueError):
        device_id(b"short")


def test_control_frames_use_the_versioned_envelope() -> None:
    frame = json.loads(control("ping", {"nonce": "n"}))
    assert set(frame) == {"v", "id", "type", "timestamp", "payload"}
    assert (
        frame["v"] == 1
        and frame["type"] == "ping"
        and isinstance(frame["timestamp"], int)
    )
    assert parse_control(control("pong", {"nonce": "n"})).payload == {"nonce": "n"}
    for bad in (
        "[]",
        '{"v":2,"id":"x","type":"ping","timestamp":1,"payload":{}}',
        '{"v":1,"id":"","type":"ping","timestamp":1,"payload":{}}',
        '{"v":1,"id":"x","type":"rpc.request","timestamp":1,"payload":{}}',
        '{"v":1,"id":"x","type":"ping","timestamp":true,"payload":{}}',
        '{"v":1,"id":"x","type":"ping","timestamp":1,"payload":[]}',
        "not json",
    ):
        with pytest.raises(FrameError):
            parse_control(bad)
    with pytest.raises(FrameError):
        parse_message(control("ping", {}).encode())
    assert parse_message(message("rpc.request", {"method": "m"}, "r1")).id == "r1"


def test_fragments_round_trip_up_to_16_mib() -> None:
    for size in (0, CHUNK, CHUNK + 1, 3 * CHUNK, MAX_MESSAGE):
        data = (
            bytes(index % 253 for index in range(size))
            if size < 1 << 20
            else b"z" * size
        )
        fragments = Splitter().split(data)
        assert all(len(fragment) <= CHUNK + 17 for fragment in fragments)
        joiner = Joiner(lambda: 0.0)
        joined = [joiner.join(fragment) for fragment in fragments]
        assert joined[-1] == data and all(part is None for part in joined[:-1])
    with pytest.raises(FrameError, match="16 MiB"):
        Splitter().split(b"z" * (MAX_MESSAGE + 1))


def test_fragments_out_of_sequence_or_stale_are_refused() -> None:
    first, second, third = Splitter().split(b"q" * (2 * CHUNK + 5))
    with pytest.raises(FrameError, match="sequence"):
        Joiner(lambda: 0.0).join(second)
    joiner = Joiner(lambda: 0.0)
    joiner.join(first)
    with pytest.raises(FrameError, match="sequence"):
        joiner.join(third)
    with pytest.raises(FrameError, match="header"):
        Joiner(lambda: 0.0).join(b"DSBF\x02" + first[5:])
    now = [0.0]
    joiner = Joiner(lambda: now[0])
    joiner.join(first)
    now[0] = 31.0
    with pytest.raises(FrameError, match="sequence"):
        joiner.join(second)


def test_pairing_code_closes_after_five_misses() -> None:
    code = PairingCode(lambda: 0.0)
    value, _ = code.open()
    assert len(unb64u(value)) == 18
    for _ in range(CODE_MISSES - 1):
        assert not code.take("wrong")
    assert code.is_open()
    assert not code.take("wrong")
    assert not code.is_open()
    assert not code.take(value)


def test_pairing_code_expires_and_works_once() -> None:
    now = [100.0]
    code = PairingCode(lambda: now[0])
    value, expires = code.open()
    assert expires == 100.0 + CODE_TTL
    now[0] = expires
    assert not code.take(value)
    value, _ = code.open()
    assert not code.take(None) and code.is_open()
    assert code.take(value)
    assert not code.take(value)


def test_opening_a_code_replaces_the_open_one() -> None:
    code = PairingCode(lambda: 0.0)
    old, _ = code.open()
    new, _ = code.open()
    assert not code.take(old)
    assert code.take(new)


def test_pairing_uri_round_trip_and_checks() -> None:
    host = generate()
    offer = Offer(
        "ws://relay.test/v1/link", device_id(host.public), host.public, "c0de", "dqx"
    )
    assert parse_pairing_uri(pairing_uri(offer)) == offer
    other = Offer(
        "ws://relay.test/v1/link", device_id(generate().public), host.public, "c", ""
    )
    with pytest.raises(ValueError, match="does not match"):
        parse_pairing_uri(pairing_uri(other))
    with pytest.raises(ValueError, match="invalid relay"):
        parse_pairing_uri(
            pairing_uri(Offer("https://x", offer.host, host.public, "c", ""))
        )
    with pytest.raises(ValueError, match="not a DQX pairing"):
        parse_pairing_uri("dqx://other?v=1")


def test_handshake_hello_limits() -> None:
    hello = {"name": "MacBook", "pairingCode": "abc"}
    assert decode_hello(encode_hello(hello)) == hello
    assert decode_hello(b"") == {}
    with pytest.raises(ValueError):
        encode_hello({"name": "x" * 65})
    with pytest.raises(ValueError):
        decode_hello(b'{"pairingCode": ""}')
    with pytest.raises(TypeError):
        decode_hello(b"[]")


async def test_tunnel_stages_only_move_forward_one_at_a_time() -> None:
    async def handle(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    host, client = generate(), generate()
    noise = NoiseIK(
        initiator=False,
        static=host,
        remote=client.public,
        prologue=prologue("c", "h", "d"),
    )
    # The stage table never touches the socket.
    tunnel = Tunnel(
        cast(Session, None), "c", "d", client.public, noise, handle, SystemClock()
    )
    with pytest.raises(FrameError, match="accepted to ready"):
        tunnel.advance("ready")
    tunnel.advance("handshake")
    with pytest.raises(FrameError, match="handshake to handshake"):
        tunnel.advance("handshake")
    tunnel.advance("ready")
    assert tunnel.ready
    for stage in ("accepted", "handshake", "ready"):
        with pytest.raises(FrameError):
            tunnel.advance(stage)
    tunnel.close()
    assert not tunnel.ready


async def test_a_call_cut_off_while_sending_leaves_no_unseen_error() -> None:
    async def handle(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    class Stalled:
        """A relay socket that takes the message only after the tunnel has closed."""

        def __init__(self) -> None:
            self.reached, self.go = asyncio.Event(), asyncio.Event()

        async def submit(self, write: Callable[[], Awaitable[None]]) -> None:
            self.reached.set()
            await self.go.wait()
            await write()

        async def put(self, text: str) -> None:
            raise AssertionError("A closed tunnel sent a fragment")

    host, client = generate(), generate()
    noise = NoiseIK(
        initiator=False,
        static=host,
        remote=client.public,
        prologue=prologue("c", "h", "d"),
    )
    session = Stalled()
    tunnel = Tunnel(
        cast(Session, session), "c", "d", client.public, noise, handle, SystemClock()
    )
    tunnel.advance("handshake")
    tunnel.advance("ready")
    loop = asyncio.get_running_loop()
    created: list[asyncio.Future[Any]] = []
    original = loop.create_future

    def recording() -> asyncio.Future[Any]:
        created.append(original())
        return created[-1]

    with patch.object(loop, "create_future", recording):
        async with asyncio.timeout(5):
            call = asyncio.create_task(tunnel.call("noop", {}, 5))
            await session.reached.wait()
            tunnel.close()
            session.go.set()
            with pytest.raises(Offline):
                await call
    assert created
    # asyncio's own flag for "Future exception was never retrieved" when collected.
    assert not any(future._log_traceback for future in created)  # pyright: ignore[reportAttributeAccessIssue]


def test_pacing_stays_under_half_the_relays_limits_across_tunnels() -> None:
    pacer = Pacer()
    now, sent = 0.0, []
    # Two tunnels share one socket: a large message to each, interleaved with small frames.
    for index in range(2000):
        size = 66_000 if index % 3 else 300
        now += pacer.delay(now, size)
        sent.append((now, size))
    # Every one-second window, wherever it starts: the relay counts fixed windows.
    end, total = 0, 0
    for start, (at, _) in enumerate(sent):
        while end < len(sent) and sent[end][0] < at + 1:
            total += sent[end][1]
            end += 1
        assert end - start <= MAX_FRAMES_PER_SECOND + 1 < RELAY_FRAMES
        assert total <= MAX_BYTES_PER_SECOND + 66_000 < RELAY_BYTES
        total -= sent[start][1]
    assert sent[-1][0] > 1000 * 66_000 / MAX_BYTES_PER_SECOND


class Instant:
    """A clock whose sleeps pass at once, for loops with nothing else waiting."""

    def __init__(self) -> None:
        self.time = 0.0

    def now(self) -> float:
        return self.time

    async def sleep(self, seconds: float) -> None:
        self.time += seconds
        await asyncio.sleep(0)


class Reached(Exception):
    pass


@pytest.mark.parametrize("jitter", [0.0, 0.5, 1.0])
async def test_back_within_the_longest_wait_after_600_s_down(jitter: float) -> None:
    clock, attempts = Instant(), []

    async def attempt() -> bool:
        attempts.append(clock.time)
        if clock.time >= 600:
            raise Reached
        return False

    async with asyncio.timeout(5):
        with pytest.raises(Reached):
            await reconnect(attempt, (1, 60), clock, lambda: jitter)
    waits = [later - earlier for earlier, later in pairwise(attempts)]
    factor = 0.8 + 0.4 * jitter
    assert waits[:7] == pytest.approx([d * factor for d in (1, 2, 4, 8, 16, 32, 60)])
    longest = 60 * 1.2 + 1e-9
    assert max(waits) <= longest
    assert attempts[-1] - 600 <= longest


async def test_waits_start_short_again_after_reaching_the_relay() -> None:
    clock, attempts = Instant(), []
    outcomes = iter([False, False, False, True, False, False])

    async def attempt() -> bool:
        attempts.append(clock.time)
        outcome = next(outcomes, None)
        if outcome is None:
            raise Reached
        return outcome

    async with asyncio.timeout(5):
        with pytest.raises(Reached):
            await reconnect(attempt, (1, 60), clock, lambda: 0.5)
    waits = [later - earlier for earlier, later in pairwise(attempts)]
    assert waits == pytest.approx([1, 2, 4, 1, 2, 4])
