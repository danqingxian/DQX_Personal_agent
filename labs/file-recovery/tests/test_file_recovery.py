import asyncio
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from dqx.hands.tools import Tools
from dqx.hands.workspace import staged
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Fenced, Replay, ToolState
from tests.test_runtime import Clock, FlakyAgent


async def claim(store: SQLiteStore, tools: Tools, turn_id: str) -> Run:
    turn = await store.start_run(turn_id)
    assert turn
    return Run(
        Runtime(store, FlakyAgent(0), tools), turn, await store.thread_events("s", "t")
    )


async def save(run: Run, version: str) -> None:
    await run.reply(
        [
            {
                "type": "tool_use",
                "id": "save",
                "name": "write_file",
                "input": {"path": "article", "content": version},
            }
        ]
    )


async def finish(run: Run) -> None:
    await run.settle()
    await run.reply([{"type": "text", "text": "done"}])


async def test_recovery_honors_withdrawn_replay_safety(tmp_path: Path) -> None:
    class OriginalTools(Tools):
        def replay(self, name: str) -> Replay:
            return Replay.SAFE

    clock = Clock()
    file = tmp_path / "ws" / "article"
    file.parent.mkdir()
    async with (
        httpx.AsyncClient(trust_env=False) as http,
        SQLiteStore(tmp_path, clock) as store,
    ):
        head, _ = await store.accept_turn("s", "t", "one", "save v1")
        old = await claim(store, OriginalTools(http, file.parent), head.id)
        await save(old, "v1")
        [call] = await store.tool_calls(old.turn)
        await store.mark(old.turn, call, ToolState.RUNNING)
        file.write_text("edited")
        clock.time += 31
        recover = await claim(store, Tools(http, file.parent), head.id)
        await recover.settle()
        assert file.read_text() == "edited"
        [card] = (await store.snapshot("s")).interactions
        assert card["kind"] == "reconcile"


async def interrupted_write(path: Path) -> None:
    async with (
        httpx.AsyncClient(trust_env=False) as http,
        SQLiteStore(path, Clock()) as store,
    ):
        tools = Tools(http, path / "ws")
        head, _ = await store.accept_turn("s", "t", "one", "save v1")
        old = await claim(store, tools, head.id)
        await save(old, "v1")
        await old.settle()


@pytest.mark.parametrize("edited", [False, True])
async def test_crash_after_replace_before_receipt(tmp_path: Path, edited: bool) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.test_file_recovery",
        str(tmp_path),
        env={**os.environ, "DQX_CRASH_AT": "tool.executing"},
    )
    assert await asyncio.wait_for(process.wait(), 10) == -signal.SIGKILL
    file = tmp_path / "ws" / "article"
    assert file.read_text() == "v1"
    if edited:
        file.write_text("v1 plus an edit")
    clock = Clock()
    clock.time += 31
    async with (
        httpx.AsyncClient(trust_env=False) as http,
        SQLiteStore(tmp_path, clock) as store,
    ):
        [head] = await store.open_turns()
        recover = await claim(store, Tools(http, file.parent), head.id)
        await recover.settle()
        cards = (await store.snapshot("s")).interactions
        if edited:
            assert file.read_text() == "v1 plus an edit"
            assert [card["kind"] for card in cards] == ["reconcile"]
        else:
            assert not cards
            [result] = [e.data for e in recover.history() if e.type == "tool.result"]
            assert not result["result"]["is_error"]
            assert file.read_text() == "v1"


async def test_late_write_cannot_overwrite_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    file = tmp_path / "ws" / "article"
    ready, resume = threading.Event(), threading.Event()

    @contextmanager
    def pause_first(
        workspace: Path, name: str, text: str
    ) -> Iterator[Callable[[], None]]:
        with staged(workspace, name, text) as publish:
            if not ready.is_set():
                ready.set()
                assert resume.wait(10)
            yield publish

    monkeypatch.setattr("dqx.hands.tools.staged", pause_first)
    async with (
        httpx.AsyncClient(trust_env=False) as http,
        SQLiteStore(tmp_path, clock) as a,
        SQLiteStore(tmp_path, clock) as b,
    ):
        tools = Tools(http, file.parent)
        one, _ = await a.accept_turn("s", "t", "one", "save v1")
        old = await claim(a, tools, one.id)
        await save(old, "v1")
        pending = asyncio.create_task(old.settle())
        try:
            assert await asyncio.to_thread(ready.wait, 5)
            clock.time += 31
            takeover = await claim(b, tools, one.id)
            await takeover.settle()
            assert takeover.finished
            [card] = (await b.snapshot("s")).interactions
            assert card["kind"] == "reconcile" and not file.exists()
            await b.respond(card["id"], "retry", {"decision": "did_not_happen"})
            takeover = await claim(b, tools, one.id)
            await finish(takeover)
            assert file.read_text() == "v1"
            two, _ = await b.accept_turn("s", "t", "two", "save v2")
            latest = await claim(b, tools, two.id)
            await save(latest, "v2")
            await finish(latest)
            assert file.read_text() == "v2"
        finally:
            resume.set()
        with pytest.raises(ExceptionGroup) as failure:
            await pending
        [reason] = failure.value.exceptions
        assert isinstance(reason, Fenced)
        assert file.read_text() == "v2"
        assert list(file.parent.iterdir()) == [file]


if __name__ == "__main__":
    asyncio.run(interrupted_write(Path(sys.argv[1])))
