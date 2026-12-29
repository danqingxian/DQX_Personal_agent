"""A crash in the middle of a write that a read can check: the model looks first."""

import asyncio
import os
import sqlite3
import subprocess
import sys
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.agent import ChatAgent
from dqx.model.client import Reply
from dqx.runtime import runtime as kernel
from dqx.runtime.crash import KILLED, crashpoint
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Approval,
    Event,
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
    ToolState,
    Turn,
)
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done

OBSERVERS = {"pay": frozenset({"payments"})}


class Ledger:
    def __init__(self, directory: Path) -> None:
        self.file = directory / "effects"

    def replay(self, name: str) -> Replay:
        return Replay.SAFE if name == "payments" else Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        with self.file.open("a") as log:
            print(call.name, file=log)
        if call.name == "pay":
            crashpoint("tool.executing")
        return ToolOutcome(f"{call.name} ok")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        raise AssertionError(call)


def use(name: str, call_id: str) -> Reply:
    block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
    return Reply([block], "tool_use", {})


async def die(directory: Path, clock: Clock, *first: str) -> None:
    blocks = [block for name in first for block in use(name, name).content]
    async with (
        SQLiteStore(directory, clock) as store,
        Runtime(
            store,
            ChatAgent(FakeModel(Reply(blocks, "tool_use", {}), "done")),
            Ledger(directory),
            observers=OBSERVERS,
        ) as runtime,
    ):
        await runtime.submit("s", "t", "request", "pay once")
        await until_done(runtime)


async def kill_at(
    tmp_path: Path, clock: Clock, point: str, first: tuple[str, ...] = ("pay",)
) -> None:
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.test_observe", str(tmp_path), str(clock.now())]
        + list(first),
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DQX_CRASH_AT": point},
        timeout=10,
        check=False,
    )
    assert child.returncode == KILLED
    clock.time += 31


async def resume(
    tmp_path: Path, clock: Clock, model: FakeModel
) -> tuple[list[Event], list[str]]:
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(
            store, ChatAgent(model), Ledger(tmp_path), observers=OBSERVERS
        ) as runtime,
    ):
        await until_done(runtime)
        events = await store.events_after("s", 0)
    return events, (tmp_path / "effects").read_text().split()


def answer(messages: list[dict[str, Any]]) -> dict[str, Any]:
    (block,) = messages[-1]["content"]
    return block


async def test_model_is_told_and_must_look_before_it_writes_again(
    tmp_path: Path,
) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, "tool.executing")
    model = FakeModel(
        use("pay", "again"), use("payments", "look"), use("pay", "after"), "done"
    )
    events, effects = await resume(tmp_path, clock, model)

    assert events[-1].type == "turn.succeeded"
    told, refused, looked, paid = (answer(call) for call in model.calls)
    assert told["tool_use_id"] == "pay" and "may or may not" in told["content"]
    assert refused["is_error"] and refused["content"].startswith("Not run.")
    assert looked["content"] == "payments ok"
    assert paid["content"] == "pay ok"
    assert effects == ["pay", "payments", "pay"]
    states = [e.data["state"] for e in events if e.type == "tool.result"]
    assert states == [
        ToolState.UNKNOWN,
        ToolState.DENIED,
        ToolState.SUCCEEDED,
        ToolState.SUCCEEDED,
    ]
    assert not any(e.type == "interaction.requested" for e in events)


async def test_a_read_from_the_same_reply_settles_nothing(tmp_path: Path) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, "tool.executing", ("pay", "payments"))
    model = FakeModel(
        use("pay", "again"), use("payments", "look"), use("pay", "after"), "done"
    )
    _, effects = await resume(tmp_path, clock, model)
    again, _, after = (answer(call) for call in model.calls[1:])
    assert again["content"].startswith("Not run.")
    assert after["content"] == "pay ok"
    assert effects.count("pay") == 2


async def test_a_write_from_the_same_reply_waits_too(tmp_path: Path) -> None:
    clock = Clock()
    # Dies when the first is marked as started and the second is not.
    await kill_at(tmp_path, clock, "tool.started", ("pay", "tip"))
    model = FakeModel(use("payments", "look"), use("tip", "after"), "done")
    events, effects = await resume(tmp_path, clock, model)
    told, refused = model.calls[0][-1]["content"]
    assert "may or may not" in told["content"]
    assert refused["content"].startswith("Not run.")
    assert effects == ["payments", "tip"]
    assert events[-1].type == "turn.succeeded"


@pytest.mark.parametrize("asked", [ToolState.AWAITING_APPROVAL, ToolState.RUNNING])
async def test_the_owners_word_on_a_call_lets_it_run_before_a_look(
    tmp_path: Path, asked: ToolState
) -> None:
    """Approved before the crash, or answered "it did not happen" after it.

    Neither says anything about the lost payment. They are decisions on this very
    call, and asking the owner twice would be worse.
    """
    clock = Clock()
    pay, tip = (
        ToolCall(name, "", name, name, {}, Replay.NEVER) for name in ("pay", "tip")
    )
    async with SQLiteStore(tmp_path, clock) as store:
        turn, _ = await store.accept_turn("s", "t", "request", "pay and tip")
        run = await store.start_run(turn.id)
        assert run is not None
        calls = [replace(call, turn=turn.id) for call in (pay, tip)]
        blocks = [use(call.name, call.name).content[0] for call in calls]
        await store.commit_reply(run, blocks, calls)
        await store.mark(run, calls[0], ToolState.RUNNING)
        card = Approval("always", clock.now() + 1000)
        gated = asked == ToolState.AWAITING_APPROVAL
        await store.mark(run, calls[1], asked, approval=card if gated else None)
        if gated:
            (card_id,) = cards(await store.events_after("s", 0))
            await store.respond(card_id, "yes", {"decision": "approve"})
    clock.time += 31  # the process died here
    (tmp_path / "effects").touch()

    model = FakeModel(use("payments", "look"), "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(
            store, ChatAgent(model), Ledger(tmp_path), observers=OBSERVERS
        ) as runtime,
    ):
        if not gated:
            async with aclosing(runtime.subscribe("s", 0)) as stream:
                asked_for = (e async for e in stream if isinstance(e, Event))
                card_id = await anext(c async for e in asked_for for c in cards([e]))
            await runtime.respond(card_id, "no", {"decision": "did_not_happen"})
        await until_done(runtime)
    told, tipped = model.calls[0][-1]["content"]
    assert "may or may not" in told["content"]
    assert tipped["content"] == "tip ok"
    assert (tmp_path / "effects").read_text().split() == ["tip", "payments"]


def cards(events: list[Event]) -> list[str]:
    return [e.data["id"] for e in events if e.type == "interaction.requested"]


async def test_second_crash_between_the_notice_and_the_model(tmp_path: Path) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, "tool.executing")
    await kill_at(tmp_path, clock, "tool.recorded")
    model = FakeModel(use("payments", "look"), "done")
    events, effects = await resume(tmp_path, clock, model)
    assert events[-1].type == "turn.succeeded"
    assert "may or may not" in answer(model.calls[0])["content"]
    assert effects == ["pay", "payments"]


async def test_unsettled_write_outlives_its_turn(tmp_path: Path) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, "tool.executing")
    await resume(tmp_path, clock, FakeModel("I am not sure it went through."))
    model = FakeModel(use("pay", "next"), "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(
            store, ChatAgent(model), Ledger(tmp_path), observers=OBSERVERS
        ) as runtime,
    ):
        after = (await store.events_after("s", 0))[-1].id
        await runtime.submit("s", "t", "second", "try again")
        await until_done(runtime, after)
    assert answer(model.calls[1])["content"].startswith("Not run.")
    assert (tmp_path / "effects").read_text().split() == ["pay"]


async def test_progress_resets_the_retry_budget(tmp_path: Path) -> None:
    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        turn, _ = await store.accept_turn("s", "t", "request", "long work")
        for step in range(10):
            run = await store.start_run(turn.id)
            assert run is not None
            call = ToolCall(f"e{step}", turn.id, f"c{step}", "look", {}, Replay.SAFE)
            await store.commit_reply(run, use("look", f"c{step}").content, [call])
            await store.mark(run, call, ToolState.RUNNING)
            await store.mark(run, call, ToolState.SUCCEEDED, ToolOutcome("ok"))
            await store.apply(run)
            clock.time += 31
        for _ in range(3):
            assert await store.start_run(turn.id) is not None
            clock.time += 31
        assert await store.start_run(turn.id) is None
        assert (await store.events_after("s", 0))[-1].type == "turn.failed"


async def test_frozen_process_does_not_act_after_its_lease(tmp_path: Path) -> None:
    clock = Clock()

    class Frozen(SQLiteStore):
        async def mark(
            self,
            turn: Turn,
            call: ToolCall,
            state: ToolState,
            result: ToolOutcome | None = None,
            *,
            approval: Approval | None = None,
        ) -> None:
            await super().mark(turn, call, state, result, approval=approval)
            if state == ToolState.RUNNING and call.call_id == "first":
                clock.time += 31  # asleep right after its last commit

    model = FakeModel(use("pay", "first"), use("payments", "look"), "done")
    async with (
        asyncio.timeout(5),
        Frozen(tmp_path, clock) as store,
        Runtime(
            store, ChatAgent(model), Ledger(tmp_path), observers=OBSERVERS
        ) as runtime,
    ):
        await runtime.submit("s", "t", "request", "pay once")
        events = await until_done(runtime)
    assert events[-1].type == "turn.succeeded"
    assert "may or may not" in answer(model.calls[1])["content"]
    assert (tmp_path / "effects").read_text().split() == ["payments"]


async def test_storage_error_while_renewing_ends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel, "_RENEW_EVERY", 0.01)
    failures = 3

    class Flaky(SQLiteStore):
        async def renew(self, turn: Turn) -> None:
            nonlocal failures
            if failures:
                failures -= 1
                raise sqlite3.OperationalError("disk I/O error")
            await super().renew(turn)
            renewed.set()

    class Patient:
        async def run(self, run: Run) -> None:
            await renewed.wait()
            await run.reply([{"type": "text", "text": "done"}])

    renewed = asyncio.Event()
    async with (
        asyncio.timeout(5),
        Flaky(tmp_path, Clock()) as store,
        Runtime(store, Patient()) as runtime,
    ):
        await runtime.submit("s", "t", "request", "slow work")
        events = await until_done(runtime)
    assert events[-1].type == "turn.succeeded"
    assert sum(e.type == "turn.started" for e in events) == 1


async def test_storage_error_while_looking_for_work_ends_nothing(
    tmp_path: Path,
) -> None:
    looks = 0

    class Flaky(SQLiteStore):
        async def open_turns(self) -> list[Turn]:
            nonlocal looks
            looks += 1
            if looks == 1:
                raise sqlite3.OperationalError("disk I/O error")
            return await super().open_turns()

    async with (
        asyncio.timeout(5),
        Flaky(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(FakeModel("done"))) as runtime,
    ):
        await runtime.submit("s", "t", "request", "hello")
        events = await until_done(runtime)
    assert looks > 1
    assert events[-1].type == "turn.succeeded"


if __name__ == "__main__":
    asyncio.run(die(Path(sys.argv[1]), Clock(float(sys.argv[2])), *sys.argv[3:]))
