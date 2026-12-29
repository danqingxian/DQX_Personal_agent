import json
from pathlib import Path

from dqx.harness.agent import ChatAgent
from dqx.harness.consolidate import consolidate, digest
from dqx.harness.memory import Memory
from dqx.model.client import Reply
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from tests.fake import FakeModel
from tests.test_runtime import Clock, FlakyAgent


async def start(store: SQLiteStore, thread: str) -> Run:
    queued, _ = await store.accept_turn("s", thread, thread, thread)
    turn = await store.start_run(queued.id)
    assert turn
    return Run(
        Runtime(store, FlakyAgent(0)), turn, await store.thread_events("s", thread)
    )


async def test_duplicates_and_digest_need_no_model_and_respect_forget(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        for key in ("first", "repeat"):
            await memory.remember(owner, key, "preference", "Prefer short answers")
        await memory.remember(owner, "city", "fact", "Paris")
        assert not await digest(memory)
        model = FakeModel()
        await consolidate(await start(store, "job"), memory, ChatAgent(model).call)
        assert not model.calls
        assert {r["id"] for r in await memory.list()} == {"repeat", "city"}
        before = await digest(memory)
        assert "Prefer short answers" in before and "Paris" not in before
        assert not await digest(Memory(store, "another"))
        await memory.remember(owner, "later", "preference", "Use metric units")
        assert await digest(memory) == before
        await memory.forget(owner, "forget", "repeat")
        assert not await digest(memory)


async def test_contradictions_use_only_newer_owner_evidence_and_resume_once(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "old", "preference", "Use miles")
        await memory.remember(owner, "new", "preference", "Use kilometres")
        await memory.remember(owner, "other", "preference", "Prefer trains")
        await owner.record("tool.requested", {"name": "fetch_url", "execution_id": "a"})
        await owner.record("tool.result", {"execution_id": "a"})
        web = Run(owner.runtime, owner.turn, await store.thread_events("s", "owner"))
        await memory.remember(web, "web", "preference", "Use feet")

        proposals = [["old", "new"], ["new", "old"], ["other", "web"], ["web", "new"]]
        model = FakeModel(json.dumps({"supersedes": proposals}))
        job = await start(store, "job")
        await consolidate(job, memory, ChatAgent(model).call)
        assert "Use feet" not in str(model.calls)
        await store.release(job.turn)
        await consolidate(await start(store, "job"), memory, ChatAgent(model).call)
        assert len(model.calls) == 1
        rows = {r["id"]: r for r in await memory.list()}
        assert set(rows) == {"new", "web", "other"}
        assert rows["new"]["supersedes"] == "old"
        events = await store.thread_events("s", "job")
        assert sum(e.type == "memory.consolidated" for e in events) == 1
        assert any(
            e.type == "memory.changed"
            and e.data["id"] == "old"
            and e.data["status"] == "superseded"
            for e in events
        )
        preferences = await digest(memory)
        assert "kilometres" in preferences and "trains" in preferences
        assert "miles" not in preferences and "feet" not in preferences


async def test_forgotten_replacement_cannot_supersede_an_active_memory(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "old", "fact", "Home is Paris")
        await memory.remember(owner, "new", "fact", "Home is London")

        async def review(
            run: Run, system: str, messages: list[Message], *, preview: bool
        ) -> Reply:
            await memory.forget(owner, "remove", "new")
            await memory.remember(owner, "late", "fact", "Home is Tokyo")
            text = '{"supersedes":[["old","new"],["late","old"]]}'
            return Reply([{"type": "text", "text": text}], "end_turn", {})

        await consolidate(await start(store, "job"), memory, review)
        assert {r["id"] for r in await memory.list()} == {"old", "late"}


async def test_selected_preference_tracks_owner_edits_until_deleted(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "city", "preference", "Only Taipei")
        await consolidate(
            await start(store, "job"), memory, ChatAgent(FakeModel()).call
        )

        await memory.remember(owner, "other", "preference", "Avoid flights")
        edit = await memory.edit("city", "first", "Also Hsinchu")
        latest = await memory.edit(edit["id"], "second", "Only Tainan")
        text = await digest(memory)
        assert "Only Tainan" in text and "Taipei" not in text and "Hsinchu" not in text
        assert "Avoid flights" not in text
        assert not await digest(Memory(store, "guest"))
        await memory.edit(latest["id"], "remove", None)
        assert not await digest(memory)


async def test_edit_while_consolidating_keeps_correction_and_rejects_old_merge(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        owner = await start(store, "owner")
        await memory.remember(owner, "a", "preference", "Prefer trains")
        await memory.remember(owner, "b", "preference", "Prefer flying")

        async def review(
            run: Run, system: str, messages: list[Message], *, preview: bool
        ) -> Reply:
            await memory.edit("b", "correction", "Prefer a window seat")
            await memory.remember(owner, "late", "preference", "Lunch at twelve")
            text = '{"supersedes":[["a","b"]]}'
            return Reply([{"type": "text", "text": text}], "end_turn", {})

        await consolidate(await start(store, "job"), memory, review)
        text = await digest(memory)
        assert "window seat" in text and "trains" in text
        assert "flying" not in text and "Lunch" not in text
