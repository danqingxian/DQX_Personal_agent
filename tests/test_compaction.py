import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory
from dqx.model.client import Reply
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall, ToolOutcome
from tests.fake import FakeModel, checkpoint
from tests.test_recovery import Probe
from tests.test_runtime import Clock, until_done


async def crash_after_flush(directory: Path) -> None:
    def use(key: str) -> dict[str, object]:
        return {
            "type": "tool_use",
            "name": "write_file",
            "id": key,
            "input": {"path": "notes", "content": "tea"},
        }

    history = FakeModel(
        Reply([use("old-call")], "tool_use", {}),
        "old reply",
        Reply([use("kept-call")], "tool_use", {}),
        "recent reply",
    )
    async with SQLiteStore(directory, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        # The retained question predates the terminal event of the dropped turn.
        await store.accept_turn("s", "t", "first", "I like tea. Check the menu.")
        await store.accept_turn("s", "t", "second", "Check today's menu.")
        async with Runtime(
            store, ChatAgent(history), Probe(directory, Replay.SAFE)
        ) as runtime:
            seeded = await until_done(runtime, count=2)
        model = FakeModel(
            json.dumps(
                [
                    {
                        "kind": "fact",
                        "text": "Likes tea",
                        "ids": [
                            next(e.id for e in seeded if e.type == "message.committed")
                        ],
                    }
                ]
            ),
            "[]",
            checkpoint("Earlier conversation"),
            "answer",
        )
        async with Runtime(
            store, ChatAgent(model, memory=memory, budget=20, keep=160)
        ) as runtime:
            await runtime.submit("s", "t", "third", "What is available?")
            await until_done(runtime, seeded[-1].id)


@pytest.mark.parametrize("point", ["memory.flushed", "context.compacted"])
async def test_restart_while_compacting(tmp_path: Path, point: str) -> None:
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.test_compaction", str(tmp_path)],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DQX_CRASH_AT": point},
        timeout=10,
        check=False,
    )
    assert child.returncode == KILLED
    clock = Clock()
    clock.time += 31
    summarized = point == "context.compacted"
    model = (
        FakeModel("answer")
        if summarized
        else FakeModel(checkpoint("Earlier conversation"), "answer")
    )
    async with asyncio.timeout(5), SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        before = await store.events_after("s", 0)
        first, second = [e for e in before if e.type == "turn.succeeded"]
        assert any(e.type == "context.compacted" for e in before) == summarized
        (fact,) = await memory.list()
        assert fact["text"] == "Likes tea"
        assert fact["source"]["ids"] == [
            next(e.id for e in before if e.type == "message.committed")
        ]
        tail = [
            {"role": e.data["role"], "content": e.data["content"]}
            for e in before
            if e.turn != first.turn and e.type == "message.committed"
        ]
        assert (
            tail[1]["content"][0]["id"]
            == tail[2]["content"][0]["tool_use_id"]
            == "kept-call"
        )

        async with Runtime(
            store, ChatAgent(model, memory=memory, budget=20, keep=160)
        ) as runtime:
            resumed = await until_done(runtime, before[-1].id)
        assert resumed[-1].type == "turn.succeeded"
        assert resumed[-1].turn == before[-1].turn
        assert await memory.list() == [fact]
        assert not any(e.type == "memory.changed" for e in resumed)
        (compacted,) = [e for e in before + resumed if e.type == "context.compacted"]
        assert compacted.data["through"] == first.id < second.id
        assert compacted.data["summary"] == "Earlier conversation"
        assert compacted.data["tainted"] is False
        if summarized:
            (final_call,) = model.calls
        else:
            summary_call, final_call = model.calls
            assert "old-call" in str(summary_call) and "kept-call" not in str(
                summary_call
            )
        assert "old-call" not in str(final_call)
        assert "Earlier conversation" in str(final_call)
        assert final_call[-len(tail) :] == tail


if __name__ == "__main__":
    asyncio.run(crash_after_flush(Path(sys.argv[1])))


@pytest.mark.parametrize(
    ("stage", "bad"),
    [
        ("fenced", "```json\n[]\n```"),
        ("flush", "garbage"),
        ("flush", '[{"kind":"preference","text":"unfounded","ids":[999999]}]'),
        ("flush", '[{"text":"bad","kind":[]}]'),
        ("flush", Reply([{"type": "text", "text": "[]"}], "max_tokens", {})),
        ("summary", Reply([{"type": "text", "text": "partial"}], "max_tokens", {})),
        ("summary", " "),
    ],
)
async def test_failed_compaction_never_blocks_the_next_question(
    tmp_path: Path, stage: str, bad: str | Reply
) -> None:
    attempts = (
        [bad, checkpoint("summary")]
        if stage == "fenced"
        else (["[]"] if stage == "summary" else []) + [bad, bad]
    )
    model = FakeModel(
        "initial",
        *attempts,
        "answer",
        "[]",
        checkpoint("later summary"),
        "later answer",
    )
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        async with Runtime(
            store, ChatAgent(model, memory=memory, budget=1, keep=0)
        ) as runtime:
            last = 0
            for question in ("first", "second", "third"):
                await runtime.submit("s", "t", question, question)
                events = await until_done(runtime, last)
                last = events[-1].id
                assert events[-1].type == "turn.succeeded"
                if question == "second" and stage != "fenced":
                    (failure,) = [
                        e for e in events if e.type == "context.compaction_failed"
                    ]
                    assert (
                        failure.data["stage"] == stage and failure.data["attempts"] == 2
                    )
                    assert "initial" in str(model.calls[-1])
                elif question != "first":
                    assert any(e.type == "context.compacted" for e in events)
            assert "later summary" in str(model.calls[-1])


async def test_summary_failure_does_not_flush_the_overlap_again(tmp_path: Path) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        mem = Memory(store)
        await mem.setup()
        async with Runtime(store, ChatAgent(FakeModel("ok"))) as runtime:
            await runtime.submit("s", "t", "first", "I like tea.")
            first = await until_done(runtime)
        fact = json.dumps(
            [
                {
                    "kind": "fact",
                    "text": "Prefers tea",
                    "ids": [next(e.id for e in first if e.type == "message.committed")],
                }
            ]
        )
        model = FakeModel(fact, "", "", "ok", "[]", checkpoint("summary"), "done")
        async with Runtime(
            store, ChatAgent(model, memory=mem, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "t", "second", "Try again")
            second = await until_done(runtime, first[-1].id)
            assert any(
                e.type == "context.compaction_failed" and e.data["stage"] == "summary"
                for e in second
            )
            await runtime.submit("s", "t", "third", "Another question")
            third = await until_done(runtime, second[-1].id)
            assert third[-1].type == "turn.succeeded"
            assert "Try again" in str(model.calls[4]) and "I like tea" not in str(
                model.calls[4]
            )
            assert [
                e.data["count"] for e in second + third if e.type == "memory.flushed"
            ] == [1, 0]
            assert len(await mem.list()) == 1


@pytest.mark.parametrize("tool", ["cloud_desktop", "browser_screenshot"])
async def test_compact_a_turn_with_a_large_screenshot(
    tmp_path: Path, tool: str
) -> None:
    pixels = "iVBORw0K" * 45_000

    class Screen(Probe):
        async def start(self, call: ToolCall) -> ToolOutcome:
            return ToolOutcome("data:image/png;base64," + pixels)

    call = {"type": "tool_use", "id": "screen", "name": tool, "input": {}}
    model = FakeModel(
        Reply([call], "tool_use", {}),
        "The report is open.",
        "[]",
        checkpoint("Looked at report"),
        "It was open.",
    )
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        async with Runtime(
            store,
            ChatAgent(model, memory=memory, budget=1, keep=0),
            Screen(tmp_path, Replay.SAFE),
        ) as runtime:
            await runtime.submit("s", "t", "first", "Check the report")
            first = await until_done(runtime)
            assert first[-1].type == "turn.succeeded"
            await runtime.submit("s", "t", "second", "Was it open?")
            second = await until_done(runtime, first[-1].id)
        assert any(e.type == "context.compacted" for e in second)
        assert second[-1].type == "turn.succeeded"
        assert pixels in str(model.calls[1])
        assert pixels[:64] not in str(model.calls[2:])
        assert "The report is open." in str(model.calls[3])
        stored = await store.events_after("s", 0)
        assert any(
            e.type == "tool.result" and pixels in e.data["result"]["content"]
            for e in stored
        )
