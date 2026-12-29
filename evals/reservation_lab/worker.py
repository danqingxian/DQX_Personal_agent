"""The sacrificial process only executes an already-approved, durable call."""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from dqx.app.bots import Bots
from dqx.app.takeover import BrowserTools
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from evals.computer import claim

from .planner import SYSTEM, Planner

SESSION = "practice"


@asynccontextmanager
async def worker(
    folder: Path, socket: Path, now: float, command: Path | None = None
) -> AsyncIterator[Runtime]:
    async with SQLiteStore(folder, Clock(now)) as store:
        desktop = BrowserTools(store, "dqx", [], path=socket)
        names = ["browser_read", "browser_click"]
        await Bots(store, "dqx").setup(Planner.model, names)
        tools = [tool for tool in desktop.definitions if tool["name"] in names]
        agent = ChatAgent(Planner(folder, command), tools, system=SYSTEM)
        yield Runtime(store, agent, desktop, Policy())


async def execute(folder: Path, socket: Path) -> None:
    async with worker(folder, socket, 2) as runtime:
        (turn,) = (await runtime.snapshot(SESSION)).turns
        run = await claim(runtime, turn.id)
        await run.settle()
        raise AssertionError("Expected browser.executed to kill this process")


if __name__ == "__main__":
    asyncio.run(execute(Path(sys.argv[1]), Path(sys.argv[2])))
