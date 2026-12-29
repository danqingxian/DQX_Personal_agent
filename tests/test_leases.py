import asyncio
from pathlib import Path

import pytest

from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Fenced, Run, Turn
from tests.test_runtime import Clock


async def test_two_runtimes_race_for_the_same_head(tmp_path: Path) -> None:
    clock = Clock()
    ready, claimed = asyncio.Barrier(2), asyncio.Barrier(2)
    finished = asyncio.Event()
    calls: list[str] = []

    class RacingStore(SQLiteStore):
        async def start_run(self, turn_id: str) -> Turn | None:
            # Both workers selected the head before either enters the claim transaction.
            await ready.wait()
            turn = await super().start_run(turn_id)
            await claimed.wait()
            return turn

    class Agent:
        async def run(self, run: Run) -> None:
            calls.append(run.turn.id)
            await run.reply([{"type": "text", "text": "done"}])
            finished.set()

    async with (
        asyncio.timeout(5),
        RacingStore(tmp_path, clock) as first,
        RacingStore(tmp_path, clock) as second,
    ):
        head, _ = await first.accept_turn("s", "t", "request", "hello")
        async with Runtime(first, Agent()), Runtime(second, Agent()):
            await finished.wait()
        events = await second.events_after("s", 0)

    assert calls == [head.id]
    assert sum(e.type == "turn.started" for e in events) == 1
    assert sum(e.data.get("role") == "assistant" for e in events) == 1
    assert events[-1].type == "turn.succeeded"


@pytest.mark.parametrize("same_owner", [False, True])
async def test_renewal_expiry_and_fencing(tmp_path: Path, same_owner: bool) -> None:
    clock = Clock()
    async with (
        SQLiteStore(tmp_path, clock) as first,
        SQLiteStore(tmp_path, clock) as second,
    ):
        head, _ = await first.accept_turn("s", "t", "one", "first")
        tail, _ = await first.accept_turn("s", "t", "two", "second")
        assert await second.start_run(tail.id) is None
        old = await first.start_run(head.id)
        assert old is not None
        with pytest.raises(Fenced):
            await second.record(old, "foreign", {})
        clock.time += 10
        await first.renew(old)
        clock.time += 20
        assert await second.start_run(head.id) is None
        await first.record(old, "renewed", {})
        clock.time += 10
        with pytest.raises(Fenced):
            await first.renew(old)
        with pytest.raises(Fenced):
            await first.record(old, "expired", {})

        owner = first if same_owner else second
        current = await owner.start_run(head.id)
        assert current is not None and current.runs == old.runs + 1
        with pytest.raises(Fenced):
            await first.record(old, "stale", {})
        with pytest.raises(Fenced):
            await first.commit_reply(old, [{"type": "text", "text": "stale"}])
        await owner.commit_reply(current, [{"type": "text", "text": "current"}])
        assert await second.start_run(tail.id) is not None
        events = await first.events_after("s", 0)

    assert not {"foreign", "expired", "stale"}.intersection(e.type for e in events)
    assert [e.data["content"] for e in events if e.data.get("role") == "assistant"] == [
        [{"type": "text", "text": "current"}]
    ]


async def test_clock_rollback_cannot_create_a_second_head(tmp_path: Path) -> None:
    clock = Clock()
    async with (
        SQLiteStore(tmp_path, clock) as first,
        SQLiteStore(tmp_path, clock) as second,
    ):
        head, _ = await first.accept_turn("s", "t", "one", "first")
        running = await first.start_run(head.id)
        assert running is not None
        clock.time -= 10
        tail, _ = await second.accept_turn("s", "t", "two", "second")
        assert await second.start_run(tail.id) is None
        await first.commit_reply(running, [{"type": "text", "text": "done"}])
        assert await second.start_run(tail.id) is not None
