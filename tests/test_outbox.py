import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from dqx.app.commands import emit, setup
from dqx.app.outbox import drain, notifications, queue
from dqx.runtime.crash import KILLED
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock


async def victim(path: Path) -> None:
    async with SQLiteStore(path, Clock(5)) as store:
        await setup(store)

        def prepare(db: sqlite3.Connection) -> None:
            event = emit(
                db,
                "s",
                "item",
                "notify.decided",
                {
                    "item": "i",
                    "title": "job",
                    "source": "invite",
                    "summary": "review",
                    "decision": "now",
                },
                5,
            )
            queue(db, "s", "n", "web", event, 5)

        await store.transaction(prepare)
        await drain(store)


@pytest.mark.parametrize("point", ["outbox.delivering", "outbox.delivered"])
async def test_web_delivery_and_ack_are_atomic(tmp_path: Path, point: str) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_outbox import victim;asyncio.run(victim(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": point},
    )
    assert await process.wait() == KILLED
    async with SQLiteStore(tmp_path, Clock(6)) as store:
        await asyncio.gather(drain(store), drain(store))
        events = await store.events_after("s", 0)
        (delivered,) = [e for e in events if e.type == "notify.delivered"]
        assert delivered.thread == "main"
        assert notifications(events, delivered.id - 1) == []
        assert notifications(events, delivered.id)[0]["id"] == "n"
