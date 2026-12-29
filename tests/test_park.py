import asyncio
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Replay, Run, ToolCall, TurnStatus
from tests.test_runtime import Clock, until_done

ON = "computer:mac"
DEADLINE = 1000.0
WAIT = {"kind": "signal", "on": ON, "deadline": DEADLINE, "interaction": None}


@dataclass
class Parker:
    """Checks for an answer and parks until one comes, as the Codex adapter waits."""

    ready: bool = False
    runs: list[int] = field(default_factory=list)
    waits: list[bool] = field(default_factory=list)
    # Runs once, after the first check and before the first wait().
    between: Callable[[], Awaitable[None]] | None = None

    async def run(self, run: Run) -> None:
        self.runs.append(run.number)
        while not self.ready:
            if run.turn.updated_at >= DEADLINE:
                await run.fail("deadline", "Nothing came back in time")
                return
            if self.between:
                between, self.between = self.between, None
                await between()
            parked = await run.wait(ON, DEADLINE)
            self.waits.append(parked)
            if parked:
                return
        while not run.finished:
            await run.inbox()
            await run.reply([{"type": "text", "text": "answered"}])


async def until(runtime: Runtime, kind: str, after: int = 0) -> Event:
    async with aclosing(runtime.subscribe("s", after)) as stream:
        async for frame in stream:
            if isinstance(frame, Event) and frame.type == kind:
                return frame
    raise AssertionError(f"stream ended before {kind}")


async def pending_wakes(store: SQLiteStore) -> int:
    return await store.transaction(
        lambda db: db.execute(
            "SELECT count(*) FROM signals WHERE kind='wake' AND consumed IS NULL"
        ).fetchone()[0],
        read=True,
    )


async def test_park_records_the_wait_in_the_row_and_the_log(tmp_path: Path) -> None:
    agent = Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "ask", "hello")
        waiting = await until(runtime, "turn.waiting")
        (turn,) = (await runtime.snapshot("s")).turns
        lease = await store.transaction(
            lambda db: tuple(
                db.execute("SELECT lease_owner,lease_expires FROM turns").fetchone()
            ),
            read=True,
        )
        assert await store.open_turns() == []
    assert turn.status == TurnStatus.WAITING
    assert turn.wait == waiting.data == WAIT
    assert lease == (None, None)
    assert agent.runs == [1] and agent.waits == [True]


async def test_only_its_own_signal_wakes_a_parked_turn_once(tmp_path: Path) -> None:
    agent = Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "ask", "hello")
        first = await until(runtime, "turn.waiting")
        await runtime.signal("computer:other")
        assert await store.open_turns() == []
        await runtime.signal(ON)
        await until(runtime, "turn.waiting", first.id)
        # The consumed wake must not wake the second park.
        assert await store.open_turns() == []
        assert await pending_wakes(store) == 0
        events = await store.events_after("s", first.id)
    assert agent.runs == [1, 2] and agent.waits == [True, True]
    assert [(e.type, e.data.get("kind")) for e in events] == [
        ("signal.consumed", "wake"),
        ("turn.started", None),
        ("turn.waiting", "signal"),
    ]


async def test_a_steer_stays_pending_until_the_signal(tmp_path: Path) -> None:
    agent = Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "ask", "hello")
        await until(runtime, "turn.waiting")
        steered, created = await runtime.submit("s", "t", "more", "also this")
        assert steered.id == turn.id and not created
        assert await store.open_turns() == []
        agent.ready = True
        await runtime.signal(ON)
        events = await until_done(runtime)
    assert agent.runs == [1, 2]
    parked = next(i for i, e in enumerate(events) if e.type == "turn.waiting")
    assert [(e.type, e.data.get("kind")) for e in events[parked + 1 :]] == [
        ("signal.received", "steer"),
        ("signal.consumed", "wake"),
        ("turn.started", None),
        ("signal.consumed", "steer"),
        ("message.committed", None),
        ("message.committed", None),
        ("turn.succeeded", None),
    ]
    assert events[-3].data["content"] == [{"type": "text", "text": "also this"}]


async def test_the_deadline_wakes_a_parked_turn(tmp_path: Path) -> None:
    clock, agent = Clock(), Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "ask", "hello")
        await until(runtime, "turn.waiting")
        clock.time = DEADLINE - 1
        assert await store.open_turns() == []
        clock.time = DEADLINE
        runtime.wake()
        events = await until_done(runtime)
    assert agent.runs == [1, 2]
    assert events[-1].type == "turn.failed"
    assert events[-1].data["error"]["code"] == "deadline"
    assert "signal.consumed" not in [e.type for e in events]


async def test_a_signal_before_wait_makes_it_return_false(tmp_path: Path) -> None:
    checked, resume = asyncio.Event(), asyncio.Event()

    async def between() -> None:
        checked.set()
        await resume.wait()

    agent = Parker(between=between)
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "ask", "hello")
        await checked.wait()
        # The answer lands after the agent looked. The turn is still RUNNING,
        # so the wake marks nothing and only the counter remembers it.
        agent.ready = True
        await runtime.signal(ON)
        resume.set()
        events = await until_done(runtime)
    assert agent.runs == [1] and agent.waits == [False]
    assert "turn.waiting" not in [e.type for e in events]


async def test_a_signal_queued_behind_the_park_still_wakes_it(tmp_path: Path) -> None:
    holding, release = threading.Event(), threading.Event()
    tasks: list[asyncio.Task[None]] = []

    def hold(db: sqlite3.Connection) -> None:
        holding.set()
        assert release.wait(5)

    agent = Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):

        async def answer() -> None:
            agent.ready = True
            await runtime.signal(ON)

        async def let_go() -> None:
            assert agent.ready  # answer() has counted and queued its wake
            release.set()

        async def between() -> None:
            tasks.append(asyncio.create_task(store.transaction(hold)))
            await asyncio.to_thread(holding.wait, 5)
            # Both start only once wait() has queued the park behind the held
            # writer, and in this order, so the park is still uncommitted when
            # the signal is raised.
            tasks.append(asyncio.create_task(answer()))
            tasks.append(asyncio.create_task(let_go()))

        agent.between = between
        await runtime.submit("s", "t", "ask", "hello")
        events = await until_done(runtime)
        await asyncio.gather(*tasks)
    assert agent.runs == [1, 2] and agent.waits == [True]
    assert [(e.type, e.data.get("kind")) for e in events if "signal" in e.type] == [
        ("signal.consumed", "wake")
    ]
    assert events[-1].type == "turn.succeeded"


async def test_park_refuses_a_turn_with_tool_calls_outstanding(tmp_path: Path) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        queued, _ = await store.accept_turn("s", "t", "ask", "hello")
        turn = await store.start_run(queued.id)
        assert turn
        use = {"type": "tool_use", "id": "c", "name": "probe", "input": {}}
        call = ToolCall("x", turn.id, "c", "probe", {}, Replay.SAFE)
        assert not await store.commit_reply(turn, [use], [call])
        with pytest.raises(ValueError, match="outstanding"):
            await store.park(turn, ON, DEADLINE)
        (current,) = (await store.snapshot("s")).turns
        events = await store.events_after("s", 0)
    assert current.status == TurnStatus.RUNNING and current.wait is None
    assert "turn.waiting" not in [e.type for e in events]


async def test_cancel_closes_a_parked_turn_at_once(tmp_path: Path) -> None:
    agent = Parker()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "ask", "hello")
        waiting = await until(runtime, "turn.waiting")
        await runtime.cancel(turn.id, "stop")
        await runtime.signal(ON)
        events = await store.events_after("s", waiting.id)
        snapshot = await runtime.snapshot("s")
        assert await store.open_turns() == []
    assert [e.type for e in events] == [
        "signal.received",
        "signal.consumed",
        "turn.cancelled",
    ]
    assert snapshot.turns == []
    assert agent.runs == [1]


async def test_parking_starts_a_fresh_retry_budget(tmp_path: Path) -> None:
    clock = Clock()
    async with asyncio.timeout(5), SQLiteStore(tmp_path, clock) as store:
        queued, _ = await store.accept_turn("s", "t", "ask", "hello")
        for _ in range(2):
            assert await store.start_run(queued.id)
            clock.time += 31  # A crashed run never releases its lease.
        third = await store.start_run(queued.id)
        assert third and third.runs == 3
        await store.park(third, ON, DEADLINE)
        assert await store.wake("computer:other") == []
        assert await store.wake(ON) == ["s"]
        for run in (4, 5, 6):
            turn = await store.start_run(queued.id)
            assert turn and turn.runs == run
            assert await pending_wakes(store) == 0
            clock.time += 31
        assert await store.start_run(queued.id) is None
        (failed,) = (await store.snapshot("s")).turns
    assert failed.status == TurnStatus.FAILED
    assert failed.error and failed.error["code"] == "retry_limit"


async def park_and_die(directory: Path, clock: Clock) -> None:
    async with (
        asyncio.timeout(5),
        SQLiteStore(directory, clock) as store,
        Runtime(store, Parker()) as runtime,
    ):
        await runtime.submit("s", "t", "ask", "hello")
        await asyncio.Event().wait()  # The park's crash point ends the process.


@pytest.mark.parametrize("wake", ["signal", "deadline"])
async def test_a_turn_killed_after_parking_stays_parked(
    tmp_path: Path, wake: str
) -> None:
    clock = Clock()
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.test_park", str(tmp_path), str(clock.now())],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DQX_CRASH_AT": "turn.waiting"},
        # Starting Python and importing pytest took over 10 s under load.
        timeout=60,
        check=False,
    )
    assert child.returncode == KILLED
    agent = Parker(ready=True)
    async with asyncio.timeout(5), SQLiteStore(tmp_path, clock) as store:
        assert await store.open_turns() == []
        (turn,) = (await store.snapshot("s")).turns
        events = await store.events_after("s", 0)
        (waiting,) = [e for e in events if e.type == "turn.waiting"]
        assert turn.status == TurnStatus.WAITING
        assert turn.wait == waiting.data == WAIT
        async with Runtime(store, agent) as runtime:
            if wake == "signal":
                await runtime.signal(ON)
            else:
                clock.time = DEADLINE
                runtime.wake()
            resumed = await until_done(runtime, waiting.id)
    assert agent.runs == [2]
    assert [e.data["run"] for e in resumed if e.type == "turn.started"] == [2]
    assert resumed[-1].type == "turn.succeeded"


async def test_a_signal_from_another_process_before_the_park(tmp_path: Path) -> None:
    clock = Clock()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        SQLiteStore(tmp_path, clock) as elsewhere,
    ):
        agent = Parker()

        async def between() -> None:
            agent.ready = True
            await Runtime(elsewhere, agent).signal(ON)

        agent.between = between
        async with Runtime(store, agent) as runtime:
            await runtime.submit("s", "t", "ask", "hello")
            events = await until_done(runtime)
        assert await pending_wakes(store) == 0
    assert agent.runs == [1] and agent.waits == [False]
    assert events[-1].type == "turn.succeeded"


if __name__ == "__main__":
    asyncio.run(park_and_die(Path(sys.argv[1]), Clock(float(sys.argv[2]))))
