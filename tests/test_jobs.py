"""Reloads, retries and an optimistic runner never adopt a failing checkout."""

import asyncio
import base64
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from dqx.app import items
from dqx.app.pages import checkout, jobs
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.pages.engineering_example import SAMPLE
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import RequestIdConflict
from evals.clock import Clock

type Report = Callable[[str], Awaitable[None]]


def create() -> Data:
    return {
        "runner": "codex",
        "goal": "处理午夜",
        "example": True,
        "check": "python",
        "name": "接机",
        "request_id": "new",
    }


async def start(store: SQLiteStore) -> jobs.Jobs:
    await store.transaction(lambda db: db.execute(items.SCHEMA))
    desk = jobs.Jobs(store)
    await desk.setup()
    return desk


@pytest.mark.skipif(sys.platform != "darwin", reason="Real macOS Seatbelt acceptance")
async def test_take_over_failed_work_and_independently_recheck_before_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    go = asyncio.Event()
    waiting = asyncio.Event()

    async def first(root: Path, prompt: str, progress: Report) -> str:
        calls.append(prompt)
        await progress("先跑原测试")
        waiting.set()
        await go.wait()
        (root / "clockwork.py").write_text(SAMPLE["clockwork.py"] + "\n# 第一次尝试\n")
        return "测试通过"

    async def second(root: Path, prompt: str, progress: Report) -> str:
        calls.append(prompt)
        assert "第一次尝试" in (root / "clockwork.py").read_text()
        (root / "clockwork.py").write_text(
            "from datetime import datetime,timedelta\n"
            "def shift_time(start,minutes):\n"
            "    return (datetime.strptime(start,'%H:%M')+timedelta(minutes=sum(minutes))).strftime('%H:%M')\n"
        )
        return "请复查"

    monkeypatch.setattr(jobs, "_available", lambda _: True)
    monkeypatch.setattr(jobs.codex_agent, "execute", first)
    monkeypatch.setattr(jobs.dsh_agent, "execute", second)
    async with SQLiteStore(tmp_path, Clock(1000)) as store:
        desk = await start(store)
        a = await desk.act("", create())
        key = a["id"]
        assert not calls and (await desk.act("", create()))["id"] == key
        body = {"request_id": "job1", "action": "run", "revision": a["revision"]}
        with pytest.raises(InvalidPage):
            await desk.act(key, body)
        body["authorized"] = True
        await desk.act(key, body)
        await asyncio.wait_for(waiting.wait(), 3)
        assert (await desk.act(key, body))["state"] == "running"
        with pytest.raises(RequestIdConflict):
            await desk.act(key, body | {"runner": "dsh"})
        task = desk.active[key]
        go.set()
        await task
        b = await desk.read(key)
        v = b["versions"][0]
        assert v["verdict"] == "fail" and "failures=3" in v["test"]
        with pytest.raises(InvalidPage):
            await desk.act(
                key,
                {"request_id": "adopt", "action": "accept", "revision": b["revision"]},
            )
        with pytest.raises(InvalidPage):
            await desk.act(key, {"action": "download", "version": 1})
        await desk.act(
            key,
            {
                "request_id": "job2",
                "action": "again",
                "revision": b["revision"],
                "runner": "dsh",
                "note": "别忘了倒推",
                "authorized": True,
            },
        )
        await desk.active[key]
        c = await desk.read(key)
        assert (
            len(calls) == 2 and "别忘了倒推" in calls[-1] and "failures=3" in calls[-1]
        )
        assert c["versions"][1]["verdict"] == "pass"
        with pytest.raises(items.Conflict):
            await desk.act(
                key,
                {"request_id": "stale", "action": "accept", "revision": b["revision"]},
            )
        await desk.act(
            key, {"request_id": "ok", "action": "accept", "revision": c["revision"]}
        )
        await desk.close()

    async with SQLiteStore(tmp_path, Clock(2000)) as store:
        desk = await start(store)
        d = await desk.read(key)
        assert [v["accepted"] for v in d["versions"]] == [False, True]
        package = await desk.act(key, {"action": "download", "version": 2})
        files = checkout.unpack(base64.b64decode(package["data"]))
        assert files["test_clockwork.py"] == SAMPLE["test_clockwork.py"]
        assert "timedelta" in files["clockwork.py"]
        assert (
            "timedelta"
            not in (await desk.act(key, {"action": "summary", "version": 2}))["text"]
        )
        await desk.close()


async def test_restart_never_replays_engineering_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def blocked(root: Path, prompt: str, progress: Report) -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return ""

    monkeypatch.setattr(jobs, "_available", lambda _: True)
    monkeypatch.setattr(jobs.codex_agent, "execute", blocked)
    async with SQLiteStore(tmp_path, Clock(1000)) as store:
        desk = await start(store)
        a = await desk.act("", create())
        key = a["id"]
        body = {
            "request_id": "job1",
            "action": "run",
            "revision": a["revision"],
            "authorized": True,
        }
        await desk.act(key, body)
        await asyncio.wait_for(started.wait(), 3)
        await desk.close()
        assert stopped.is_set()
    async with SQLiteStore(tmp_path, Clock(1001)) as store:
        desk = await start(store)
        assert (await desk.act(key, body))["state"] == "stopped"
        assert not desk.active
        await desk.close()


def test_wrapped_source_archive_skips_dependencies_and_preserves_original_names() -> (
    None
):
    files = {
        "project/项目.py": "# 梅子\r\n",
        "project/node_modules/index.js": "x",
        "project/.git/config": "x",
    }
    assert checkout.load(
        {"zip": base64.b64encode(checkout.archive(files)).decode()}
    ) == ({"项目.py": "# 梅子\r\n"}, 2)


@pytest.mark.parametrize(
    "name",
    [
        "../original",
        "project/.env.local",
        "project/.ssh/config",
        "/tmp/elsewhere",
        "a\\\\b",
    ],
)
def test_owner_archive_is_not_an_ambient_grant(name: str) -> None:
    with pytest.raises(InvalidPage):
        checkout.load(
            {"zip": base64.b64encode(checkout.archive({name: "hidden"})).decode()}
        )
