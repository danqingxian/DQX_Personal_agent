import asyncio
import hashlib
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app.commands import setup
from dqx.app.http import create_app
from dqx.app.timers import Timers, fire_due
from dqx.harness.deadline import deadline
from dqx.harness.fold import ZONE
from dqx.harness.policy import Policy
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand, Snapshot
from evals.clock import Clock
from tests.test_http import AUTH
from tests.test_runtime import FlakyAgent


async def arm(path: Path) -> None:
    async with SQLiteStore(path, Clock(0)) as store:
        await setup(store)
        queued, _ = await store.accept_turn("s", "item", "start", "follow up")
        turn = await store.start_run(queued.id)
        assert turn
        run = Run(Runtime(store, FlakyAgent(0), Timers()), turn, [])
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "once",
                    "name": "follow_up",
                    "input": {"in": 30, "note": "check"},
                },
                {
                    "type": "tool_use",
                    "id": "daily",
                    "name": "schedule",
                    "input": {"cron": "0 8 * * *", "note": "brief"},
                },
            ]
        )
        await run.settle()
        await run.reply([{"type": "text", "text": "armed"}])


async def fire(path: Path) -> None:
    async with SQLiteStore(path, Clock(3 * 86400)) as store:
        await fire_due(store)


async def test_timer_snapshot_matches_replay_across_concurrent_firings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await arm(tmp_path)
    clock = Clock(0)
    async with SQLiteStore(tmp_path, clock) as store:
        runtime = Runtime(store, FlakyAgent(0))
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())

        async def snapshot_then_fire(session: str) -> Snapshot:
            snap = await store.snapshot(session)
            clock.advance_to(3 * 86400)
            assert await fire_due(store) == 2
            return snap

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            path = "/api/sessions/s/snapshot"
            with monkeypatch.context() as patch:
                patch.setattr(runtime, "snapshot", snapshot_then_fire)
                before = (await client.get(path)).json()
            after = (await client.get(path)).json()

        armed = [
            e.data for e in await store.events_after("s", 0) if e.type == "timer.armed"
        ]
        assert before["timers"] == armed
        timers = {t["id"]: t for t in before["timers"]}
        events = await store.events_after("s", before["cursor"])
        assert events[-1].id == after["cursor"]
        once, daily = [e.data for e in events if e.type == "timer.fired"]
        assert once["next_due"] is None
        del timers[once["id"]]
        assert daily["next_due"] > timers[daily["id"]]["due_at"]
        timers[daily["id"]]["due_at"] = daily["next_due"]
        assert after["timers"] == list(timers.values())


@pytest.mark.parametrize("point", ["timer.before_commit", "timer.committed"])
async def test_timer_kill_and_catchup(tmp_path: Path, point: str) -> None:
    await arm(tmp_path)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_timers import fire;asyncio.run(fire(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": point},
    )
    assert await process.wait() == KILLED
    await fire(tmp_path)
    async with SQLiteStore(tmp_path, Clock(3 * 86400)) as store:
        assert await fire_due(store) == 0
        events = await store.events_after("s", 0)
        fired = [e.data for e in events if e.type == "timer.fired"]
        assert len(fired) == 2
        assert fired[0]["late_by"] == 3 * 86400 - 30
        # The routine says 08:00 on the owner's clock, whatever offset that zone had then.
        assert fired[1]["next_due"] == datetime(1970, 1, 4, 8, tzinfo=ZONE).timestamp()
        assert len((await store.snapshot("s")).turns) == 2


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"deadline": "next Friday"}, "deadline must be ISO local time with offset"),
        (
            {"deadline": "2027-02-12T15:00:00"},
            "deadline must be ISO local time with offset",
        ),
        ({"deadline": "1970-01-01T00:00:00+00:00"}, "has already passed"),
        (
            {"deadline": "2027-02-12T15:00:00+08:00", "weekday": "Friday"},
            "weekday must be an integer",
        ),
        (
            {"deadline": "2027-02-12T15:00:00+08:00", "weekday": 4},
            "weekday 4 does not match deadline 2027-02-12, which is weekday 5",
        ),
    ],
)
def test_deadline_errors_say_what_to_fix(args: dict[str, Any], message: str) -> None:
    with pytest.raises(InvalidCommand, match=re.escape(message)):
        deadline(args, 1)


async def test_follow_up_hands_the_date_mistake_back_to_the_model(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        runtime = Runtime(store, FlakyAgent(0), Timers(), Policy())
        queued, _ = await runtime.submit("s", "main", "remind", "remind me on Friday")
        turn = await store.start_run(queued.id)
        assert turn
        run = Run(runtime, turn, await store.thread_events(turn.session, turn.thread))
        wrong = {"note": "pack", "deadline": "2027-02-12T15:00:00+08:00", "weekday": 4}
        await run.reply(
            [{"type": "tool_use", "id": "r", "name": "follow_up", "input": wrong}]
        )
        await run.settle()
        (result,) = [e.data for e in run.history() if e.type == "tool.result"]
        assert result["result"]["is_error"]
        assert result["result"]["content"].startswith("weekday 4 does not match")
