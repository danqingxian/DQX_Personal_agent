"""An unusable model reply is recorded, never run, and answered again in the same Turn."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from dqx.harness.agent import REJECTIONS, ChatAgent
from dqx.model.client import ModelError, Reply
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Message, Replay, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done

LEAK = ModelError(
    "模型返回了无效的工具指令。本次回复未执行，请重试。", code="model_protocol"
)
TOOLS = [{"name": "probe", "description": "", "input_schema": {"type": "object"}}]


class Leaky(FakeModel):
    """Raises the scripted errors first, as the client does after a leak."""

    def __init__(
        self, failures: list[ModelError | None], *replies: str | Reply
    ) -> None:
        super().__init__(*replies)
        self.failures = iter(failures)
        self.requests: list[list[Message]] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.requests.append(messages)
        if failure := next(self.failures, None):
            raise failure
        async for part in super().stream(system, messages, tools):
            yield part


class Probe:
    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def start(self, call: ToolCall) -> ToolOutcome:
        return ToolOutcome("probed")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None


def last_text(messages: list[Message]) -> str:
    return messages[-1]["content"][-1].get("text", "")


async def converse(directory: Path, model: Leaky) -> list[Event]:
    async with (
        SQLiteStore(directory, Clock()) as store,
        Runtime(store, ChatAgent(model, TOOLS), Probe()) as runtime,
    ):
        await runtime.submit("s", "t", "request", "probe it")
        return await until_done(runtime)


async def test_rejected_reply_is_answered_again_in_the_same_turn(
    tmp_path: Path,
) -> None:
    call = Reply(
        [{"type": "tool_use", "id": "one", "name": "probe", "input": {}}],
        "tool_use",
        {},
    )
    model = Leaky([LEAK], call, "done")
    events = await converse(tmp_path, model)

    assert events[-1].type == "turn.succeeded"
    assert [e.data["run"] for e in events if e.type == "turn.started"] == [1]
    (rejected,) = [e for e in events if e.type == "reply.rejected"]
    assert rejected.data["code"] == "model_protocol" and rejected.data["tools"]
    # The rejected attempt ran nothing and its markup never reaches the model.
    (requested,) = [e for e in events if e.type == "tool.requested"]
    assert requested.id > rejected.id
    retry = model.requests[1]
    assert retry[-1]["role"] == "user" and len(retry) == len(model.requests[0])
    assert "Nothing was executed" in last_text(retry)
    assert "DSML" not in str(model.requests)


async def test_a_valid_reply_resets_the_count_and_the_limit_fails_the_turn(
    tmp_path: Path,
) -> None:
    call = Reply(
        [{"type": "tool_use", "id": "one", "name": "probe", "input": {}}],
        "tool_use",
        {},
    )
    model = Leaky([LEAK, LEAK, None, *[LEAK] * (REJECTIONS + 1)], call)
    events = await converse(tmp_path, model)

    assert events[-1].type == "turn.failed"
    assert events[-1].data["error"]["code"] == "model_protocol"
    assert len([e for e in events if e.type == "reply.rejected"]) == 2 + REJECTIONS
    assert len(model.requests) == 3 + REJECTIONS + 1
    assert [e.data["run"] for e in events if e.type == "turn.started"] == [1]


def test_a_request_without_tools_is_told_to_answer_in_text() -> None:
    from dqx.harness.fold import fold

    def event(id: int, kind: str, data: dict[str, Any]) -> Event:
        return Event(id, "s", "t", "turn", kind, 0.0, data)

    owner = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    events = [
        event(1, "message.committed", owner | {"origin": "owner"}),
        event(2, "reply.rejected", {"code": "model_protocol", "tools": False}),
    ]
    (message,) = fold(events, "turn")
    assert message["content"][0]["text"] == "hi"
    assert "this reply cannot use tools" in message["content"][-1]["text"]
    # The event itself is not edited by folding.
    assert len(events[0].data["content"]) == 1


async def crash(directory: Path) -> None:
    async with (
        SQLiteStore(directory, Clock()) as store,
        Runtime(store, ChatAgent(Leaky([LEAK]), TOOLS), Probe()) as runtime,
    ):
        await runtime.submit("s", "t", "request", "probe it")
        await until_done(runtime)


async def test_a_crash_after_the_rejection_resumes_with_the_correction(
    tmp_path: Path,
) -> None:
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.test_rejected", str(tmp_path)],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DQX_CRASH_AT": "reply.rejected"},
        timeout=10,
        check=False,
    )
    assert child.returncode == KILLED
    model = Leaky([], "done")
    clock = Clock(time=123.0 + 31)  # The killed worker cannot release its lease.
    async with (
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model, TOOLS), Probe()) as runtime,
    ):
        runtime.wake()
        events = await until_done(runtime)

    assert events[-1].type == "turn.succeeded"
    assert len([e for e in events if e.type == "reply.rejected"]) == 1
    assert [e.data["run"] for e in events if e.type == "turn.started"] == [1, 2]
    (request,) = model.requests
    assert "Nothing was executed" in last_text(request)


if __name__ == "__main__":
    asyncio.run(crash(Path(sys.argv[1])))
