import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.compact import _CHECKPOINT
from dqx.harness.executor import ToolExecutor
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.retired import current_reads
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from evals.run import seed, talk
from tests.fake import Checkpoints, FakeModel, checkpoint
from tests.test_fold import event, message, result
from tests.test_runtime import Clock, until_done
from tests.test_taint import use


@pytest.mark.parametrize("change", ["delete", "edit", "keep"])
async def test_past_tool_results_follow_the_record_lifetime_across_new_turns(
    tmp_path: Path, change: str
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
        tools = MemoryTools(memory)
        model = FakeModel(use("recall", query="garden"), "all done", "ok")
        agent = ChatAgent(model, tools.definitions, memory=memory)
        async with Runtime(store, agent, tools) as runtime:
            await runtime.submit("s", "chat", "one", "Check flowers")
            events = await until_done(runtime)
            (row,) = await memory.list()
            if change != "keep":
                await memory.edit(
                    row["id"], "edit", "garden rose" if change == "edit" else None
                )
            await runtime.submit("s", "chat", "two", "Tell me about the garden")
            await until_done(runtime, events[-1].id)
        first, seen, again = model.calls
        assert "orchid" not in str(first)
        assert "orchid" in str(seen)
        assert ("orchid" in str(again)) == (change == "keep")
        assert ("rose" in str(again)) == (change == "edit")
        assert "all done" in str(again)
        if change == "keep":
            assert again[: len(seen)] == seen
        (result,) = [
            e.data["result"]["content"]
            for e in await store.thread_events("s", "chat")
            if e.type == "tool.result"
        ]
        assert "orchid" in result


@pytest.mark.parametrize("operation", ["remember", "recall"])
async def test_compaction_does_not_learn_a_memory_again_from_its_own_tools(
    tmp_path: Path, operation: str
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)
        if operation == "recall":
            await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
            request = use("recall", query="garden")
            question = "Check flowers"
        else:
            request = use("remember", kind="fact", text="garden orchid")
            question = "Remember garden orchid"
        model = FakeModel(request, "done")
        async with Runtime(
            store, ChatAgent(model, tools.definitions, memory=memory), tools
        ) as runtime:
            await runtime.submit("s", "chat", "one", question)
            events = await until_done(runtime)
        (row,) = await memory.list()
        await memory.edit(row["id"], "delete", None)
        review = Checkpoints("[]", "[]", "[]", "[]")
        async with Runtime(
            store, ChatAgent(review, memory=memory, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "chat", "two", "next")
            await until_done(runtime, events[-1].id)
        assert not await memory.list()
        assert any(
            e.type == "context.compacted"
            for e in await store.thread_events("s", "chat")
        )
        # The final two requests are for summary and chat. None of the
        # preceding fact extraction inputs may promote the retired value.
        assert "orchid" not in str(review.calls[:-2])
        if operation == "recall":
            assert "orchid" not in str(review.calls)


async def test_previously_compressed_recall_is_invalidated_on_revision(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
        model = FakeModel(
            "noted", "[]", checkpoint("the garden grows orchids"), "ready"
        )
        async with Runtime(
            store, ChatAgent(model, memory=memory, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "chat", "one", "garden")
            first = await until_done(runtime)
            await runtime.submit("s", "chat", "two", "next")
            second = await until_done(runtime, first[-1].id)
        assert "orchids" in str(model.calls[-1])
        (row,) = await memory.list()
        await memory.edit(row["id"], "edit", "garden rose")
        question = FakeModel("done")
        async with Runtime(store, ChatAgent(question, memory=memory)) as runtime:
            await runtime.submit("s", "chat", "three", "garden")
            await until_done(runtime, second[-1].id)
        assert "rose" in str(question.calls[0]) and "orchid" not in str(
            question.calls[0]
        )
        assert "orchids" in str(
            [
                e.data
                for e in await store.thread_events("s", "chat")
                if e.type == "context.compacted"
            ]
        )


async def test_revision_while_summarizing_cannot_seed_this_or_the_next_request(
    tmp_path: Path,
) -> None:
    preparing = asyncio.Event()
    release = asyncio.Event()

    class PausedSummary(FakeModel):
        async def stream(
            self,
            system: str,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
        ) -> AsyncIterator[str | Reply]:
            if system == _CHECKPOINT:
                preparing.set()
                await release.wait()
            async for part in super().stream(system, messages, tools):
                yield part

    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
        model = PausedSummary("ok", "[]", checkpoint("garden orchid"), "done")
        async with Runtime(
            store, ChatAgent(model, memory=memory, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "chat", "one", "garden")
            first = await until_done(runtime)
            await runtime.submit("s", "chat", "two", "next")
            await preparing.wait()
            (record,) = await memory.list()
            await memory.edit(record["id"], "update", "garden rose")
            release.set()
            second = await until_done(runtime, first[-1].id)
        assert "orchid" in str(model.calls[-2])
        assert "orchid" not in str(model.calls[-1])
        fresh = FakeModel("done")
        async with Runtime(store, ChatAgent(fresh, memory=memory)) as runtime:
            await runtime.submit("s", "chat", "three", "garden")
            await until_done(runtime, second[-1].id)
        assert "rose" in str(fresh.calls) and "orchid" not in str(fresh.calls)


async def test_retire_delayed_save_and_learn_only_a_later_restatement(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)
        fact = "garden orchid"
        model = FakeModel("ok", use("remember", kind="fact", text=fact), "done")
        async with Runtime(
            store, ChatAgent(model, tools.definitions, memory=memory), tools
        ) as runtime:
            await runtime.submit("s", "chat", "one", "garden orchid")
            events = await until_done(runtime)
            await runtime.submit("s", "chat", "two", "Remember that")
            events = await until_done(runtime, events[-1].id)
        (record,) = await memory.list()
        model = FakeModel(use("forget", id=record["id"]), "done", "ok")
        async with Runtime(
            store, ChatAgent(model, tools.definitions, memory=memory), tools
        ) as runtime:
            await runtime.submit("s", "chat", "three", "Forget the garden orchid")
            events = await until_done(runtime, events[-1].id)
            assert not await memory.list()
            await runtime.submit("s", "chat", "four", "I grow a garden orchid again")
            events = await until_done(runtime, events[-1].id)
        latest = next(e for e in events if e.type == "message.committed")
        review = FakeModel(
            '[{"kind":"fact","text":"garden orchid","ids":[' + str(latest.id) + "]}]",
            checkpoint("Updated"),
            "ok",
        )
        async with Runtime(
            store, ChatAgent(review, memory=memory, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "chat", "five", "next")
            await until_done(runtime, events[-1].id)
        assert str(review.calls[0]).count("orchid") == 1
        assert "again" in str(review.calls[0])
        (current,) = await memory.list()
        assert current["source"]["ids"] == [latest.id]


async def test_large_recall_cannot_escape_retirement_through_a_workspace_file(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "files"
    workspace.mkdir()
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid " * 800}])
        tools = MemoryTools(memory)
        model = FakeModel(use("recall", query="garden"), "ok", "ok")
        async with Runtime(
            store,
            ChatAgent(model, tools.definitions, memory=memory),
            ToolExecutor(tools, workspace),
        ) as runtime:
            await runtime.submit("s", "chat", "one", "Check flowers")
            first = await until_done(runtime)
            (record,) = await memory.list()
            await memory.edit(record["id"], "remove", None)
            await runtime.submit("s", "chat", "two", "what is growing?")
            await until_done(runtime, first[-1].id)
        assert "orchid" in str(model.calls[1]) and "truncated" in str(model.calls[1])
        assert not list(workspace.rglob("*.txt"))
        assert "orchid" not in str(model.calls[-1])


@pytest.mark.parametrize("replacement", ["garden rose", None])
@pytest.mark.parametrize(
    "candidate", ["garden orchid", "Garden   orchid.", "garden orchid。"]
)
async def test_concurrent_management_change_wins_over_extraction_from_older_words(
    tmp_path: Path, replacement: str | None, candidate: str
) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
        (entry,) = await memory.list()
        async with Runtime(
            store, ChatAgent(FakeModel("noted"), memory=memory)
        ) as runtime:
            await runtime.submit("s", "chat", "one", "My orchid grows outdoors")
            events = await until_done(runtime)
        cited = next(e.id for e in events if e.type == "message.committed")

        class EditDuringExtraction(FakeModel):
            async def stream(
                self,
                system: str,
                messages: list[Message],
                tools: list[dict[str, Any]] | None = None,
            ) -> AsyncIterator[str | Reply]:
                if system.startswith("Extract"):
                    await memory.edit(entry["id"], "owner", replacement)
                async for part in super().stream(system, messages, tools):
                    yield part

        review = EditDuringExtraction(
            json.dumps([{"kind": "fact", "text": candidate, "ids": [cited]}]),
            "We talked about plants",
            "ok",
        )
        async with Runtime(
            store, ChatAgent(review, memory=memory, budget=1, keep=0)
        ) as runtime:
            await runtime.submit("s", "chat", "two", "next")
            completed = await until_done(runtime, events[-1].id)
        (flush,) = [e.data for e in completed if e.type == "memory.flushed"]
        assert flush["count"] == 0
        assert [row["text"] for row in await memory.list()] == (
            [replacement] if replacement else []
        )


async def test_legacy_unattributed_recall_and_its_file_preview_remain_history_only(
    tmp_path: Path,
) -> None:
    history = [
        event(1, "tool.requested", name="recall", execution_id="a", call_id="1"),
        event(
            2,
            "tool.result",
            execution_id="a",
            state="SUCCEEDED",
            result={"content": "orchid"},
        ),
        message(3, "user", result("1", "orchid")),
        event(
            4,
            "tool.requested",
            name="read_file",
            execution_id="b",
            call_id="2",
            arguments={"path": "./outputs/./a.txt"},
        ),
        event(
            5,
            "tool.result",
            execution_id="b",
            state="SUCCEEDED",
            result={"content": "orchid"},
        ),
        message(6, "user", result("2", "orchid")),
        event(
            7, "context.compacted", turn="b", through=6, summary="orchid", tainted=True
        ),
    ]
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        projected = await current_reads(memory, history, "c")
    assert "orchid" not in str(projected)
    assert history[-1].data["summary"] == "orchid"


async def test_short_saved_code_does_not_suppress_an_unrelated_preference(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)
        model = FakeModel("ok", use("remember", kind="fact", text="US"), "ok")
        async with Runtime(
            store, ChatAgent(model, tools.definitions, memory=memory), tools
        ) as rt:
            first = await talk(rt, "one", "My musical instrument is the oboe.", {})
            await talk(rt, "two", "Save my country code US.", {})
        cited = next(e.id for e in first if e.type == "message.committed")
        review = FakeModel(
            '[{"kind":"fact","text":"Plays oboe","ids":[' + str(cited) + "]}]",
            checkpoint("Music and places"),
            "ok",
        )
        async with Runtime(
            store, ChatAgent(review, memory=memory, budget=1, keep=0)
        ) as rt:
            await talk(rt, "three", "next", {})
        assert {row["text"] for row in await memory.list()} == {"US", "Plays oboe"}


async def test_rebuilt_summary_does_not_depend_on_hidden_sources(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(
            memory,
            [
                {"kind": "fact", "text": "garden orchid"},
                {"kind": "fact", "text": "lake trout"},
            ],
        )

        async def send(key: str, question: str, summary: str = "") -> str:
            model = (
                FakeModel("[]", checkpoint(summary), "ok")
                if summary
                else FakeModel("ok")
            )
            agent = ChatAgent(
                model, memory=memory, budget=1 if summary else None, keep=0
            )
            async with Runtime(store, agent) as rt:
                await talk(rt, key, question, {})
            return str(model.calls[-1])

        await send("a", "garden")
        await send("b", "lake")
        await send("c", "Train leaves from platform seven", "orchid and trout")
        await memory.edit("seed-0", "delete-a", None)
        await send("d", "keep this plan", "Train leaves from platform seven")
        await memory.edit("seed-1", "delete-b", None)
        latest = await send("e", "Which platform?")
        assert "platform seven" in latest
        assert "orchid" not in latest and "trout" not in latest


async def test_retiring_the_source_of_a_summary_also_retires_its_successor(
    tmp_path: Path,
) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"kind": "fact", "text": "garden orchid"}])
        model = FakeModel(
            "ok",
            "[]",
            checkpoint("first orchid"),
            "ok",
            "[]",
            checkpoint("second orchid"),
            "ok",
        )
        agent = ChatAgent(model, memory=memory, budget=1, keep=0)
        async with Runtime(store, agent) as runtime:
            await talk(runtime, "a", "garden", {})
            await talk(runtime, "b", "new topic", {})
            await talk(runtime, "c", "continue", {})
        assert "first orchid" in str(model.calls[-2])
        assert "second orchid" in str(model.calls[-1])
        await memory.edit("seed-0", "delete", None)
        fresh = FakeModel("ok")
        async with Runtime(store, ChatAgent(fresh, memory=memory)) as runtime:
            await talk(runtime, "d", "continue", {})
        assert "orchid" not in str(fresh.calls[-1])
        assert "continue" in str(fresh.calls[-1])
