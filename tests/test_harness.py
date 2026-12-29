import asyncio
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.fold import fold
from dqx.model.client import ModelError, Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def test_interrupted_run_excludes_later_queued_input(tmp_path: Path) -> None:
    model = FakeModel("first reply", "second reply")
    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        first, _ = await store.accept_turn("s", "t", "1", "first")
        await store.start_run(first.id)
        second, _ = await store.accept_turn("s", "t", "2", "second")
    clock.time += 31
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model)) as runtime,
    ):
        await until_done(runtime, count=2)

        history = await store.thread_events("s", "t")
        assert [e.data["run"] for e in history if e.type == "turn.started"] == [1, 2, 1]
        assert [
            [msg["content"][0]["text"] for msg in call] for call in model.calls
        ] == [["first"], ["first", "first reply", "second"]]
        assert [m["role"] for m in fold(history, second.id)] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]


def test_missing_model_name_is_a_configuration_error() -> None:
    import pytest

    class NoName(FakeModel):
        model = ""

    with pytest.raises(ValueError, match="model name"):
        ChatAgent(NoName())


LOOKUP = {"name": "lookup", "description": "", "input_schema": {"type": "object"}}


class Lookup:
    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def start(self, call: ToolCall) -> ToolOutcome:
        return ToolOutcome("found")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None


def lookup(key: str) -> Reply:
    block = {"type": "tool_use", "id": key, "name": "lookup", "input": {}}
    return Reply([block], "tool_use", {})


def outage() -> ModelError:
    return ModelError("Model HTTP 503")


@pytest.mark.parametrize("in_a_row", [False, True])
async def test_outages_end_a_turn_only_when_nothing_was_done_between_them(
    tmp_path: Path, in_a_row: bool
) -> None:
    """A task of hours meets more than three short outages. They count only in a row."""
    model = FakeModel(
        *(
            # The run that did the lookup got somewhere. The next three did not.
            [lookup("a"), outage(), outage(), outage(), outage()]
            if in_a_row
            else [
                *[lookup("a"), outage(), lookup("b"), outage()],
                *[lookup("c"), outage(), lookup("d"), outage(), "done"],
            ]
        )
    )
    async with (
        asyncio.timeout(20),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model, [LOOKUP]), Lookup()) as runtime,
    ):
        await runtime.submit("s", "t", "1", "a long task")
        last = (await until_done(runtime))[-1]
    if in_a_row:
        assert last.type == "turn.failed"
        assert last.data["error"]["message"] == "Model HTTP 503"
    else:
        assert last.type == "turn.succeeded"
