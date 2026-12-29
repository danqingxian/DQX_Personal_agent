import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Delta, Event, Run, TurnStatus


@dataclass
class Clock:
    time: float = 123.0

    def now(self) -> float:
        return self.time


@dataclass
class FlakyAgent:
    failures: int
    attempts: list[int] = field(default_factory=list)

    async def run(self, run: Run) -> None:
        self.attempts.append(run.number)
        if run.number <= self.failures:
            raise ConnectionError("interrupted")
        await run.reply([{"type": "text", "text": "ok"}])


async def until_done(runtime: Runtime, after: int = 0, count: int = 1) -> list[Event]:
    events: list[Event] = []
    async with aclosing(runtime.subscribe("s", after)) as stream:
        async for frame in stream:
            if isinstance(frame, Event):
                events.append(frame)
                if frame.type in {"turn.succeeded", "turn.failed"}:
                    count -= 1
                    if not count:
                        return events
    raise AssertionError("stream ended before terminal event")


@pytest.mark.parametrize("failures", [0, 1, 3])
async def test_retry_limit_and_one_terminal_event(
    tmp_path: Path, failures: int
) -> None:
    agent = FlakyAgent(failures)
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "key", "hello")
        await until_done(runtime)
        events = await store.events_after("s", 0)
        terminals = [
            e.type for e in events if e.type in {"turn.succeeded", "turn.failed"}
        ]
        snapshot = await runtime.snapshot("s")
        replies = [m for m in snapshot.messages if m["role"] == "assistant"]
        # Each message says when it was committed: the time of its event.
        committed = {e.id: e.at for e in events if e.type == "message.committed"}
        assert {m["id"]: m["at"] for m in snapshot.messages} == committed
        if failures == 3:
            assert agent.attempts == [1, 2, 3]
            assert terminals == ["turn.failed"]
            assert snapshot.turns[0].status == TurnStatus.FAILED
            error = snapshot.turns[0].error
            assert error == events[-1].data["error"]
            assert error and error["code"] == "retry_limit"
            assert not replies
        else:
            assert agent.attempts == list(range(1, failures + 2))
            assert terminals == ["turn.succeeded"]
            assert len(replies) == 1


async def test_crashed_runs_count_toward_limit(tmp_path: Path) -> None:
    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        turn, _ = await store.accept_turn("s", "t", "key", "hello")
        for attempt in range(1, 4):
            running = await store.start_run(turn.id)
            assert running and running.runs == attempt
            clock.time += 31

    agent = FlakyAgent(0)
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, agent) as runtime,
    ):
        events = await until_done(runtime)
        assert events[-1].type == "turn.failed"
        assert events[-1].turn == turn.id
        assert not agent.attempts


async def test_reconnect_during_preview(tmp_path: Path) -> None:
    connected, resume = asyncio.Event(), asyncio.Event()

    class Streaming:
        async def run(self, run: Run) -> None:
            await connected.wait()
            await run.preview(0, "partial")
            await resume.wait()
            await run.reply([{"type": "text", "text": "complete"}])

    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, Streaming()) as runtime,
        aclosing(runtime.subscribe("s", 0)) as live,
    ):
        turn, _ = await runtime.submit("s", "t", "key", "hello")
        first = await anext(live)
        assert isinstance(first, Event)
        uninterrupted = [first]
        seen: list[Event] = []
        async with aclosing(runtime.subscribe("s", 0)) as stream:
            async for frame in stream:
                if isinstance(frame, Delta):
                    assert frame == Delta(turn.id, 1, 0, "partial")
                    break
                seen.append(frame)
                if frame.type == "turn.started":
                    connected.set()
        resume.set()
        seen.extend(await until_done(runtime, seen[-1].id))
        async for frame in live:
            if isinstance(frame, Event):
                uninterrupted.append(frame)
                if frame.type == "turn.succeeded":
                    break
        assert seen == uninterrupted == await store.events_after("s", 0)
        assert [e.id for e in seen] == sorted({e.id for e in seen})
        assert all("partial" not in str(e.data) for e in seen)


async def test_slow_reader_sees_a_gap_before_the_latest_64_deltas(
    tmp_path: Path,
) -> None:
    first_read, sent = asyncio.Event(), asyncio.Event()

    class Streaming:
        async def run(self, run: Run) -> None:
            await run.preview(0, "0")
            await first_read.wait()
            for seq in range(1, 66):
                await run.preview(seq, str(seq))
            sent.set()
            await asyncio.Event().wait()

    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, Streaming()) as runtime,
        aclosing(runtime.subscribe("s", 0)) as stream,
    ):
        turn, _ = await runtime.submit("s", "t", "key", "hello")
        while not isinstance(frame := await anext(stream), Delta):
            continue
        assert frame == Delta(turn.id, 1, 0, "0")
        first_read.set()
        await sent.wait()
        assert [await anext(stream) for _ in range(64)] == [
            Delta(turn.id, 1, seq, str(seq)) for seq in range(2, 66)
        ]


async def test_fifo_with_equal_timestamps_and_parallel_threads(tmp_path: Path) -> None:
    release, other_done = asyncio.Event(), asyncio.Event()

    class BlockFirst:
        async def run(self, run: Run) -> None:
            if run.turn.request_id == "first":
                await release.wait()
            await run.reply([{"type": "text", "text": "done"}])
            if run.turn.request_id == "other":
                other_done.set()

    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        first, _ = await store.accept_turn("s", "a", "first", "one")
        second, _ = await store.accept_turn("s", "a", "second", "two")
        await store.accept_turn("s", "b", "other", "independent")
        async with Runtime(store, BlockFirst()) as runtime:
            await other_done.wait()
            release.set()
            events = await until_done(runtime, count=3)
        assert [
            (e.turn, e.type)
            for e in events
            if e.thread == "a" and e.type in {"turn.started", "turn.succeeded"}
        ] == [
            (first.id, "turn.started"),
            (first.id, "turn.succeeded"),
            (second.id, "turn.started"),
            (second.id, "turn.succeeded"),
        ]
