import asyncio
from contextlib import aclosing
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Event,
    Replay,
    ToolCall,
    ToolOutcome,
    ToolState,
    tool_transition,
)
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


def test_tool_transitions() -> None:
    s = ToolState
    for source, targets in (
        (s.PENDING, (s.RUNNING, s.DENIED, s.AWAITING_APPROVAL)),
        (s.AWAITING_APPROVAL, (s.RUNNING, s.DENIED)),
        (s.RUNNING, (s.SUCCEEDED, s.FAILED, s.UNKNOWN, s.WAITING)),
        (s.WAITING, (s.RUNNING, s.SUCCEEDED, s.FAILED)),
        (s.UNKNOWN, (s.SUCCEEDED, s.FAILED, s.PENDING)),
    ):
        for target in targets:
            assert tool_transition(source, target) == target
    for source in (s.UNKNOWN, s.SUCCEEDED, s.FAILED, s.DENIED):
        with pytest.raises(ValueError):
            tool_transition(source, s.RUNNING)


async def test_parallel_results_are_applied_once_in_request_order(
    tmp_path: Path,
) -> None:
    reply = Reply(
        [
            {"type": "tool_use", "id": key, "name": "lookup", "input": {"key": key}}
            for key in ("first", "second")
        ],
        "tool_use",
        {},
    )
    model = FakeModel(reply, "done")
    barrier = asyncio.Barrier(2)
    release_first = asyncio.Event()
    entries: list[tuple[ToolCall, list[Event]]] = []

    class Lookup:
        def replay(self, name: str) -> Replay:
            return Replay.SAFE

        async def start(self, call: ToolCall) -> ToolOutcome:
            entries.append((call, await store.events_after("s", 0)))
            await barrier.wait()
            if call.call_id == "first":
                await release_first.wait()
            return ToolOutcome("found " + call.arguments["key"])

        async def query(self, call: ToolCall) -> ToolOutcome | None:
            raise AssertionError("fresh call should not be queried")

    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), Lookup()) as runtime,
        aclosing(runtime.subscribe("s", 0)) as stream,
    ):
        await runtime.submit("s", "t", "request", "look up both")
        async for event in stream:
            if isinstance(event, Event) and event.type == "tool.result":
                break
        # Hold the first call until the second result is visible in a separate read.
        partial = await store.events_after("s", 0)
        release_first.set()
        events = await until_done(runtime)

    ids = {call.call_id: call.execution_id for call, _ in entries}
    assert len(entries) == len(set(ids.values())) == 2
    for call, history in entries:
        assert {
            e.data["call_id"]: e.data["execution_id"]
            for e in history
            if e.type == "tool.requested"
        } == ids
        assert any(
            e.type == "tool.started" and e.data["execution_id"] == call.execution_id
            for e in history
        )
        assert [
            e.data["content"] for e in history if e.data.get("role") == "assistant"
        ] == [reply.content]
    (recorded,) = [e for e in partial if e.type == "tool.result"]
    assert recorded.data["execution_id"] == ids["second"]
    assert recorded.data["result"]["content"] == "found second"
    assert len([e for e in partial if e.type == "message.committed"]) == 2
    results = [e for e in events if e.type == "tool.result"]
    assert [e.data["execution_id"] for e in results] == [ids["second"], ids["first"]]
    _, _, applied, _ = [e for e in events if e.type == "message.committed"]
    assert results[-1].id < applied.id
    assert applied.data["role"] == "user"
    assert [
        (block["type"], block["tool_use_id"], block["content"])
        for block in applied.data["content"]
    ] == [
        ("tool_result", "first", "found first"),
        ("tool_result", "second", "found second"),
    ]
    assert model.calls[1][-1] == {"role": "user", "content": applied.data["content"]}
    assert all("origin" not in message for message in model.calls[1])
    assert events[-1].type == "turn.succeeded"


async def test_a_bad_lookup_cannot_cancel_an_inflight_external_receipt(
    tmp_path: Path,
) -> None:
    started, receipt = asyncio.Event(), asyncio.Event()
    attempts: list[str] = []

    class Pair:
        def replay(self, name: str) -> Replay:
            return Replay.NEVER if name == "submit" else Replay.SAFE

        async def start(self, call: ToolCall) -> ToolOutcome:
            attempts.append(call.name)
            if call.name == "submit":
                started.set()
                await receipt.wait()
                return ToolOutcome("accepted")
            if attempts.count("lookup") == 1:
                await started.wait()
                task = asyncio.current_task()
                assert task is not None
                task.add_done_callback(lambda _: receipt.set())
                raise ConnectionError("interrupted lookup")
            return ToolOutcome("found")

        async def query(self, call: ToolCall) -> None:
            raise AssertionError("neither call supports query")

    request = Reply(
        [
            {"type": "tool_use", "name": name, "id": name, "input": {}}
            for name in ("submit", "lookup")
        ],
        "tool_use",
        {},
    )
    model = FakeModel(request, "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), Pair()) as runtime,
        aclosing(runtime.subscribe("s", 0)) as stream,
    ):
        await runtime.submit("s", "t", "request", "both")
        async for frame in stream:
            if isinstance(frame, Event) and frame.type in {
                "turn.waiting",
                "turn.failed",
                "turn.succeeded",
            }:
                assert frame.type == "turn.succeeded"
                break
    assert attempts.count("submit") == 1 and attempts.count("lookup") == 2
    assert [b["content"] for b in model.calls[-1][-1]["content"]] == [
        "accepted",
        "found",
    ]
