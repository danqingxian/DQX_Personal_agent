import asyncio
import os
import subprocess
import sys
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.model.client import Reply
from dqx.runtime.crash import KILLED, crashpoint
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Replay, Snapshot, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


@dataclass
class Probe:
    directory: Path
    policy: Replay
    known: bool = True

    def replay(self, name: str) -> Replay:
        return self.policy

    def record(self, action: str, call: ToolCall) -> None:
        with (self.directory / "effects").open("a") as log:
            print(action, call.execution_id, file=log)

    async def start(self, call: ToolCall) -> ToolOutcome:
        await asyncio.to_thread(self.record, "start", call)
        crashpoint("tool.executing")
        return ToolOutcome("executed")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        await asyncio.to_thread(self.record, "query", call)
        return ToolOutcome("queried") if self.known else None


async def crash(
    directory: Path, policy: Replay, interaction: str, clock: Clock
) -> None:
    reply = Reply(
        [{"type": "tool_use", "id": "one", "name": "probe", "input": {}}],
        "tool_use",
        {},
    )
    async with (
        SQLiteStore(directory, clock) as store,
        Runtime(
            store, ChatAgent(FakeModel(reply, "done")), Probe(directory, policy)
        ) as runtime,
    ):
        if interaction:
            await runtime.respond(interaction, "retry", {"decision": "did_not_happen"})
        else:
            await runtime.submit("s", "t", "request", "probe")
        await until_done(runtime)


async def kill_at(
    tmp_path: Path, clock: Clock, point: str, policy: Replay, interaction: str = ""
) -> None:
    child = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "tests.test_recovery",
            str(tmp_path),
            policy,
            interaction,
            str(clock.now()),
        ],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DQX_CRASH_AT": point},
        timeout=10,
        check=False,
    )
    assert child.returncode == KILLED
    clock.time += 31  # The killed worker cannot release its 30-second lease.


async def recover(
    probe: Probe, model: FakeModel, clock: Clock, after: int = 0
) -> tuple[list[Event], Snapshot]:
    async with (
        asyncio.timeout(5),
        SQLiteStore(probe.directory, clock) as store,
        Runtime(store, ChatAgent(model), probe) as runtime,
        aclosing(runtime.subscribe("s", after)) as stream,
    ):
        async for event in stream:
            if isinstance(event, Event) and event.type in {
                "turn.waiting",
                "turn.succeeded",
                "turn.failed",
            }:
                break
        return await store.events_after("s", after), await runtime.snapshot("s")


@pytest.mark.parametrize(
    ("point", "policy", "known", "actions", "outcome"),
    [
        ("reply.committed", Replay.SAFE, True, ["start"], "executed"),
        ("reply.committed", Replay.QUERY, True, ["start"], "executed"),
        ("reply.committed", Replay.NEVER, True, ["start"], "executed"),
        ("tool.executing", Replay.SAFE, True, ["start", "start"], "executed"),
        ("tool.executing", Replay.QUERY, True, ["start", "query"], "queried"),
        ("tool.executing", Replay.QUERY, False, ["start", "query"], None),
        ("tool.executing", Replay.NEVER, True, ["start"], None),
    ],
)
async def test_recover_tool(
    tmp_path: Path,
    point: str,
    policy: Replay,
    known: bool,
    actions: list[str],
    outcome: str | None,
) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, point, policy)
    effects = tmp_path / "effects"
    assert await asyncio.to_thread(effects.exists) == (point == "tool.executing")
    model = FakeModel("done")
    events, snapshot = await recover(Probe(tmp_path, policy, known), model, clock)

    (intent,) = [e for e in events if e.type == "tool.requested"]
    execution_id = intent.data["execution_id"]
    log = await asyncio.to_thread(effects.read_text)
    assert log.splitlines() == [f"{action} {execution_id}" for action in actions]
    assert [e.data["run"] for e in events if e.type == "turn.started"] == [1, 2]
    if outcome is None:
        assert snapshot.turns[0].status == "WAITING"
        (unknown,) = [e for e in events if e.type == "tool.unknown"]
        (waiting,) = [e for e in events if e.type == "turn.waiting"]
        assert unknown.data["execution_id"] == execution_id
        assert unknown.id < waiting.id
        assert not any(e.type == "tool.result" for e in events)
        assert not model.calls
    else:
        assert events[-1].type == "turn.succeeded"
        (result,) = [e for e in events if e.type == "tool.result"]
        assert result.data["execution_id"] == execution_id
        (applied,) = model.calls[0][-1]["content"]
        assert (applied["type"], applied["tool_use_id"], applied["content"]) == (
            "tool_result",
            "one",
            outcome,
        )


async def recover_to_wait(
    tmp_path: Path, clock: Clock, after: int
) -> tuple[Event, int]:
    events, snapshot = await recover(
        Probe(tmp_path, Replay.NEVER), FakeModel(), clock, after
    )
    (card,) = [e for e in events if e.type == "interaction.requested"]
    assert card.data["kind"] == "reconcile"
    assert "policy" not in card.data["prompt"]
    assert snapshot.turns[0].status == "WAITING"
    return card, snapshot.cursor


@pytest.mark.parametrize(
    ("decision", "crash_again"),
    [("happened", False), ("did_not_happen", False), ("did_not_happen", True)],
)
async def test_reconcile_after_restart(
    tmp_path: Path, decision: str, crash_again: bool
) -> None:
    clock = Clock()
    await kill_at(tmp_path, clock, "tool.executing", Replay.NEVER)
    card, cursor = await recover_to_wait(tmp_path, clock, 0)
    if crash_again:
        first = card
        await kill_at(tmp_path, clock, "tool.executing", Replay.NEVER, first.data["id"])
        card, cursor = await recover_to_wait(tmp_path, clock, cursor)
        assert card.data["id"] != first.data["id"]
        assert card.turn == first.turn

    model = FakeModel("done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model), Probe(tmp_path, Replay.NEVER)) as runtime,
    ):
        answer = {"decision": decision}
        if decision == "happened":
            answer["note"] = "receipt"
        await runtime.respond(card.data["id"], "answer", answer)
        resumed = await until_done(runtime, cursor)
        events = await store.events_after("s", 0)
    assert resumed[-1].turn == card.turn
    assert resumed[-1].type == "turn.succeeded"
    (intent,) = [e for e in events if e.type == "tool.requested"]
    (result,) = [e for e in events if e.type == "tool.result"]
    execution_id = intent.data["execution_id"]
    assert result.data["execution_id"] == execution_id
    assert result.data["state"] == ("FAILED" if crash_again else "SUCCEEDED")
    starts = 1 if decision == "happened" else 2
    effects = await asyncio.to_thread((tmp_path / "effects").read_text)
    assert effects.splitlines() == [f"start {execution_id}"] * starts
    (call,) = model.calls
    (applied,) = call[-1]["content"]
    assert applied["tool_use_id"] == "one"
    assert applied["is_error"] is crash_again
    if decision == "happened":
        assert "receipt" in applied["content"]
    elif not crash_again:
        assert applied["content"] == "executed"


async def test_last_attempt_crash_still_requires_reconciliation(tmp_path: Path) -> None:
    clock = Clock()
    for point in ("run.started", "run.started", "tool.executing"):
        await kill_at(tmp_path, clock, point, Replay.NEVER)

    events, snapshot = await recover(Probe(tmp_path, Replay.NEVER), FakeModel(), clock)
    assert events[-1].type == "turn.waiting"
    assert snapshot.turns[0].error is None
    (card,) = snapshot.interactions
    (unknown,) = [e for e in events if e.type == "tool.unknown"]
    assert card["kind"] == "reconcile" and card["id"] == events[-1].data["interaction"]
    assert card["execution_id"] == unknown.data["execution_id"]
    effects = await asyncio.to_thread((tmp_path / "effects").read_text)
    assert effects.splitlines() == [f"start {card['execution_id']}"]


if __name__ == "__main__":
    asyncio.run(
        crash(
            Path(sys.argv[1]),
            Replay(sys.argv[2]),
            sys.argv[3],
            Clock(float(sys.argv[4])),
        )
    )
