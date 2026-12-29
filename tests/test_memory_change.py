"""A change of mind, a temporary exception and a rule for one situation, from the tool
call to what the next request reads."""

import json
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.consolidate import consolidate, digest
from dqx.harness.memory import Memory, current_run, render
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.retired import current_reads
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ResourceMissing, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_consolidate import start
from tests.test_runtime import Clock, FlakyAgent, until_done

# 2027-01-04 08:00 in the owner's zone, a Monday.
MONDAY = 1799020800.0
DAY = 86400


async def nightly(store: SQLiteStore, memory: Memory, thread: str = "job") -> None:
    agent = ChatAgent(FakeModel('{"supersedes":[]}'))
    await consolidate(await start(store, thread), memory, agent.call)


async def test_a_change_of_mind_in_chat_moves_the_standing_preference_at_once(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "coffee", "preference", "早上喝咖啡")
        await memory.remember(owner, "train", "preference", "出差坐高铁")
        await nightly(store, memory)
        later = await start(store, "later")
        for _ in range(2):  # A crash after the commit runs the same call again.
            await memory.remember(
                later, "tea", "preference", "早上只喝茶", replaces=["coffee"]
            )
        text = await digest(memory)
        assert "只喝茶" in text and "咖啡" not in text and "高铁" in text
        assert [r["id"] for r in await memory.list()] == ["tea", "train"]
        assert (await memory.list())[0]["supersedes"] == "coffee"
        changes = [
            e.data
            for e in await store.thread_events("s", "later")
            if e.type == "memory.changed"
        ]
        assert [(c["id"], c["status"]) for c in changes] == [
            ("coffee", "superseded"),
            ("tea", "active"),
        ]
        assert changes[0]["superseded_by"] == "tea"
        # Forgetting the new one never brings the old one back.
        await memory.forget(later, "forget", "tea")
        assert "咖啡" not in await digest(memory)


async def test_one_change_can_retire_several_memories(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "a", "preference", "会议排周一")
        await memory.remember(owner, "b", "preference", "会议排周二")
        await nightly(store, memory)
        later = await start(store, "later")
        await memory.remember(
            later, "c", "preference", "会议排周四", replaces=["a", "b"]
        )
        assert await digest(memory) == 'Owner preferences\n["会议排周四"]'


async def test_the_answer_shows_what_the_new_memory_may_make_untrue(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)
        owner = await start(store, "owner")

        async def call(key: str, **args: Any) -> ToolOutcome:  # noqa: ANN401
            token = current_run.set(owner)
            try:
                return await tools.start(
                    ToolCall(key, owner.turn.id, key, "remember", args, Replay.SAFE)
                )
            finally:
                current_run.reset(token)

        first = await call("coffee", kind="preference", text="喜欢喝咖啡")
        assert first == ToolOutcome("coffee")
        # No phrase in common with 只喝茶 beyond a single character.
        second = await call("tea", kind="preference", text="以后只喝茶")
        key, note, rows = second.content.split("\n")
        assert key == "tea" and "replaces" in note
        assert json.loads(rows) == [
            {"id": "coffee", "kind": "preference", "text": "喜欢喝咖啡"}
        ]
        # The second call keeps the record it already made.
        third = await call(
            "again", kind="preference", text="以后只喝茶", replaces=["coffee"]
        )
        assert third == ToolOutcome("tea")
        assert [r["id"] for r in await memory.list()] == ["tea"]
        missing = await call("x", kind="fact", text="x", replaces=["nothing"])
        assert missing.is_error and len(await memory.list()) == 1
        for bad in (
            {"replaces": "tea"},
            {"replaces": [1]},
            {"until": 5},
            {"until": "someday"},
            {"applies": "长" * 61},
            {"until": "2099-01-01", "replaces": ["tea"]},
            {"extra": "x"},
        ):
            assert (await call("bad", kind="fact", text="x", **bad)).is_error, bad
        assert len(await memory.list()) == 1


async def test_outside_content_never_retires_what_the_owner_said(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "mine", "preference", "发票寄到公司")
        await owner.record("tool.requested", {"name": "fetch_url", "execution_id": "a"})
        await owner.record("tool.result", {"execution_id": "a"})
        web = Run(owner.runtime, owner.turn, await store.thread_events("s", "owner"))
        with pytest.raises(ValueError, match="cannot replace"):
            await memory.remember(
                web, "theirs", "preference", "发票寄到我这里", replaces=["mine"]
            )
        assert [r["id"] for r in await memory.list()] == ["mine"]
        # One read outside may still correct another one.
        await memory.remember(web, "seen", "fact", "店里九点开门")
        await memory.remember(web, "fresh", "fact", "店里十点开门", replaces=["seen"])
        assert {r["id"] for r in await memory.list()} == {"mine", "fresh"}
        with pytest.raises(ResourceMissing):
            await Memory(store, "guest").remember(
                web, "other", "fact", "x", replaces=["fresh"]
            )


async def test_a_temporary_memory_leads_until_it_ends_and_then_leaves_no_trace(
    tmp_path: Path,
) -> None:
    clock = Clock(MONDAY)
    async with SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "coffee", "preference", "早上喝咖啡")
        await nightly(store, memory)
        # The last day it holds, in the owner's zone.
        await memory.remember(
            owner, "week", "preference", "先不喝咖啡，在吃药", until="2027-01-08"
        )
        text = await digest(memory)
        assert "早上喝咖啡" in text and "Temporary" in text and "在吃药" in text
        assert "2027-01-09T00:00+08:00" in text
        both = render(await memory.recall("咖啡 早上"))
        assert "wins over a standing one" in both
        assert '"until": "2027-01-09T00:00+08:00"' in both
        recalled = [r["id"] for r in await memory.recall("还喝咖啡吗")]
        assert set(recalled) == {"coffee", "week"}
        # The nightly review leaves it alone.
        await nightly(store, memory, "second")
        assert {r["id"] for r in await memory.list()} == {"coffee", "week"}
        await owner.record(
            "context.recalled", {"ids": ["week"], "text": "在吃药", "external": False}
        )
        history = await store.thread_events("s", "owner")
        assert "在吃药" in str(
            [
                e
                for e in await current_reads(memory, history, "next")
                if "text" in e.data
            ]
        )

        clock.time = MONDAY + 5 * DAY  # Saturday
        assert [r["id"] for r in await memory.list()] == ["coffee"]
        assert [r["id"] for r in await memory.recall("还喝咖啡吗")] == ["coffee"]
        assert "在吃药" not in await digest(memory)
        # An answer in another turn that read it is masked, as for a deleted memory.
        reads = [
            e
            for e in await current_reads(memory, history, "next")
            if e.type == "context.recalled"
        ]
        assert "在吃药" not in str(reads)


async def test_rules_for_different_situations_live_side_by_side(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(
            owner, "work", "preference", "语气正式", applies="工作邮件"
        )
        await memory.remember(owner, "home", "preference", "语气随意", applies="家人")
        await memory.remember(
            owner, "again", "preference", "语气正式", applies="给老师写信"
        )
        model = FakeModel('{"supersedes":[["work","home"],["home","again"]]}')
        await consolidate(await start(store, "job"), memory, ChatAgent(model).call)
        assert {r["id"] for r in await memory.list()} == {"work", "home", "again"}
        assert '"applies": "工作邮件"' in str(model.calls[0]).replace("\\", "")
        assert "工作邮件" in await digest(memory)
        # The situation alone is enough to find it.
        assert [r["id"] for r in await memory.recall("帮我回一封工作邮件")] == ["work"]


async def test_records_from_before_the_new_columns_keep_working(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        source = {"session": "s", "thread": "t", "events": [1, 1], "origin": "owner"}

        def old(db: Any) -> None:  # noqa: ANN401
            db.execute(
                """CREATE TABLE memories(id TEXT PRIMARY KEY, bot TEXT NOT NULL,
                kind TEXT NOT NULL, text TEXT NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL,supersedes TEXT,created_at REAL NOT NULL,
                updated_at REAL NOT NULL)"""
            )
            db.executemany(
                "INSERT INTO memories VALUES(?,?,?,?,?,?,?,1,1)",
                [
                    (
                        "a",
                        "dqx",
                        "preference",
                        "old",
                        json.dumps(source),
                        "superseded",
                        None,
                    ),
                    (
                        "b",
                        "dqx",
                        "preference",
                        "new",
                        json.dumps(source),
                        "active",
                        "a",
                    ),
                ],
            )

        await store.transaction(old)
        memory = Memory(store)
        for _ in range(2):
            await memory.setup()
        (row,) = await memory.list()
        assert row["id"] == "b" and "until" not in row
        runtime = Runtime(store, FlakyAgent(0))
        async with runtime:
            await runtime.submit("s", "t", "k", "x")
            await until_done(runtime)
