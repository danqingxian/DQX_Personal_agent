"""Erasing a memory removes every copy of it DQX holds, and only that."""

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from dqx.app.http import create_app
from dqx.harness import erase
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import ToolExecutor
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.runtime.erase import MARK, InUse
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import ResourceMissing
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done
from tests.test_taint import use

SECRET = "对“花生”过敏"
WORDS = ("花生", "急诊")


def anywhere(directory: Path, word: str) -> list[str]:
    """Raw bytes, so deleted rows, free pages and the write-ahead log count too."""
    forms = [word.encode(), json.dumps(word)[1:-1].encode()]
    return [
        path.name
        for path in directory.rglob("*")
        if path.is_file() and any(form in path.read_bytes() for form in forms)
    ]


async def talked(store: SQLiteStore, memory: Memory) -> list[str]:
    """Say it, change it, read it back later, and talk about something else."""
    tools = MemoryTools(memory)
    model = FakeModel(
        use("remember", kind="fact", text=SECRET),
        "记住了：你不能吃花生，去年还进过急诊。",
        use("recall", query="过敏"),
        "订位时会说明花生的事。",
        "高铁票买好了。",
    )
    agent = ChatAgent(model, tools.definitions, memory=memory)
    executor = ToolExecutor(tools, store.directory / "workspace")
    async with Runtime(store, agent, executor, Policy()) as runtime:
        cursor = 0
        for key, text in (
            ("one", "我对“花生”过敏，去年进过急诊"),
            ("two", "帮我订餐厅，注意我的过敏"),
            ("three", "买两张高铁票"),
        ):
            await runtime.submit("s", key, key, text)
            cursor = (await until_done(runtime, cursor))[-1].id
    events = await store.events_after("s", 0)
    return list(dict.fromkeys(e.turn for e in events if e.turn))


async def test_nothing_of_it_is_left_on_disk(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        first, second, third = await talked(store, memory)
        (row,) = await memory.list()
        edited = await memory.edit(row["id"], "edit", "对花生和芝麻过敏")
        # A soft delete keeps every word of it.
        await memory.edit(edited["id"], "delete", None)
        assert anywhere(tmp_path, "花生")

        found = await erase.preview(store, "dqx", edited["id"])
        assert found["memories"] == [SECRET, "对花生和芝麻过敏"]
        assert {m["turn"] for m in found["messages"]} == {first}
        (mention,) = found["mentions"]
        assert mention["turn"] == second and "花生" in mention["text"]

        before = {e.id: (e.type, e.turn) for e in await store.events_after("s", 0)}
        result = await erase.run(store, "dqx", edited["id"], "erase", [second])
        assert result["memories"] == 2 and result["left"] == {"tables": [], "files": []}
        after = await store.events_after("s", 0)
        assert {e.id: (e.type, e.turn) for e in after} == before
        said = [e for e in after if e.turn == third and e.type == "message.committed"]
        assert "高铁票" in str(said) and MARK not in str(said)
        assert not await store.transaction(
            lambda db: db.execute("SELECT * FROM memories").fetchall(), read=True
        )
        for word in WORDS:
            assert anywhere(tmp_path, word) == [], word

        # The same request answers again; a new one finds nothing to erase.
        again = await erase.run(store, "dqx", edited["id"], "erase", [second])
        assert again["records"] == result["records"]
        with pytest.raises(ResourceMissing):
            await erase.run(store, "dqx", edited["id"], "other", [])

        # The thread still works, tool calls and all.
        model = FakeModel("好的")
        async with Runtime(store, ChatAgent(model, memory=memory)) as runtime:
            await runtime.submit("s", "one", "four", "在吗")
            await until_done(runtime, after[-1].id)
        assert MARK in str(model.calls[0])
        assert not any(word in str(model.calls[0]) for word in WORDS)
    for word in WORDS:
        assert anywhere(tmp_path, word) == [], word


async def test_a_rewording_the_owner_did_not_pick_stays_and_is_reported(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        _, second, third = await talked(store, memory)
        (row,) = await memory.list()
        note = store.directory / "workspace" / "notes.md"
        note.parent.mkdir(exist_ok=True)
        note.write_text(f"体检：{SECRET}", encoding="utf-8")
        found = await erase.preview(store, "dqx", row["id"])
        assert found["files"] == ["notes.md"]
        # A turn that never read the memory cannot be added to the erasure.
        result = await erase.run(store, "dqx", row["id"], "erase", [third])
        assert result["left"] == {"tables": [], "files": ["notes.md"]}
        assert note.exists()
        events = await store.events_after("s", 0)
        assert "订位时会说明花生的事" in str([e for e in events if e.turn == second])
        assert "高铁票" in str([e for e in events if e.turn == third])
        assert SECRET not in str([e.data for e in events])


async def test_an_open_reply_that_holds_it_must_end_first(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await talked(store, memory)
        (row,) = await memory.list()
        await store.accept_turn("s", "busy", "busy", f"写进简介：{SECRET}")
        with pytest.raises(InUse):
            await erase.run(store, "dqx", row["id"], "erase", [])
        # Nothing was half erased.
        assert (await memory.list()) == [row]
        assert SECRET in str([e.data for e in await store.events_after("s", 0)])


async def test_a_summary_that_covers_it_goes_too(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await talked(store, memory)
        (row,) = await memory.list()
        queued, _ = await store.accept_turn("s", "two", "fold", "继续")
        turn = await store.start_run(queued.id)
        assert turn
        await store.record(
            turn,
            "context.compacted",
            {
                "through": 1,
                "summary": "主人吃坚果会出事",
                "tainted": False,
                "memory_ids": [row["id"]],
                "state": {"goal": "坚果", "open": []},
                "quotes": [{"id": 1, "text": "坚果"}],
            },
        )
        await store.commit_reply(turn, [{"type": "text", "text": "好"}])
        await erase.run(store, "dqx", row["id"], "erase", [])
        assert "坚果" not in str([e.data for e in await store.events_after("s", 0)])


async def test_erasing_over_http(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await talked(store, memory)
        (row,) = await memory.list()
        runtime = Runtime(store, ChatAgent(FakeModel()))
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            path = f"/api/memories/{row['id']}/erase"
            assert (await client.get(path)).status_code == 401
            client.headers["Authorization"] = "Bearer test-only"
            assert (await client.get(path)).json()["memories"] == [SECRET]
            assert (await client.get("/api/memories/none/erase")).status_code == 404
            bad = await client.post(path, json={"request_id": "x", "also": "all"})
            assert bad.status_code == 400
            done = await client.post(path, json={"request_id": "x"})
            assert done.status_code == 200 and done.json()["memories"] == 1
            assert not (await client.get("/api/memories")).json()["memories"]
