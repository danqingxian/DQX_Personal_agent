from pathlib import Path

import pytest

from dqx.app.commands import setup
from dqx.app.scheduler import Scheduler
from dqx.harness.memory import Memory
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.test_consolidate import start
from tests.test_runtime import FlakyAgent


async def test_daily_work_is_deduplicated_across_restart_and_skips_missed_days(
    tmp_path: Path,
) -> None:
    clock = Clock(123)
    async with SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        await setup(store)
        await memory.remember(await start(store, "owner"), "id", "fact", "fact")
        for stamp in (123, 123, 3 * 86400):
            clock.advance_to(stamp)
            await Scheduler(Runtime(store, FlakyAgent(0)), memory).tick()
        assert [t.request_id for t in (await store.snapshot("_maintenance")).turns] == [
            "day-0",
            "day-3",
        ]
        with pytest.raises(ValueError):
            clock.advance_to(1)
