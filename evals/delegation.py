"""Kill the active parent or worker at each boundary and reopen its SQLite store."""

import argparse
import asyncio
import multiprocessing as mp
import os
import signal
from pathlib import Path
from tempfile import TemporaryDirectory

from dqx.app import delegation
from dqx.app.bots import Bots
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.crash import crashpoint
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from tests.fake import FakeModel
from tests.test_bots import profile

from .clock import Clock

POINTS = (
    "delegation.parent_submit",
    "tool.recorded",
    "turn.waiting",
    "delegation.child_start",
    "delegation.child_terminal",
    "delegation.child_committed",
    "delegation.parent_delivery",
    "delegation.parent_delivered",
    "tool.applied",
)


async def journey(directory: Path, now: int) -> None:
    async with SQLiteStore(directory, Clock(now)) as store:
        bots = Bots(store, "lead")
        await bots.setup("script", ["delegate"])
        await bots.change("POST", "new", "writer", profile("writer"))
        await delegation.setup(store)
        runtime = Runtime(
            store, ChatAgent(FakeModel()), delegation.Delegate(), Policy()
        )
        parent, _ = await runtime.submit("s", "main", "task", "report")
        for _ in range(8):
            await delegation.drain(store)
            if not (await store.snapshot("s")).turns:
                break
            for queued in await store.open_turns():
                turn = await store.start_run(queued.id)
                if not turn:
                    continue
                run = Run(runtime, turn, await store.thread_events("s", turn.thread))
                if turn.id == parent.id:
                    if not any(e.type == "tool.requested" for e in run.history()):
                        await run.reply(
                            [
                                {
                                    "type": "tool_use",
                                    "name": "delegate",
                                    "id": "job",
                                    "input": {
                                        "to": "writer",
                                        "task": "draft",
                                        "wait": True,
                                    },
                                }
                            ]
                        )
                    await run.settle()
                    if not run.finished:
                        assert any(
                            e.type == "tool.result"
                            and "worker answer" in e.data["result"]["content"]
                            for e in run.history()
                        )
                        await run.reply([{"type": "text", "text": "final"}])
                else:
                    crashpoint("delegation.child_start")
                    await run.reply([{"type": "text", "text": "worker answer"}])
                    crashpoint("delegation.child_committed")
        events = await store.events_after("s", 0)
        kinds = [e.type for e in events]
        for kind in ["delegation.started", "delegation.delivered", "tool.result"]:
            assert kinds.count(kind) == 1, (kind, kinds)
        assert kinds.count("turn.succeeded") == kinds.count("turn.queued") == 2
        assert (
            sum(
                b["type"] == "tool_result"
                for e in events
                if e.turn == parent.id and e.type == "message.committed"
                for b in e.data["content"]
            )
            == 1
        )


def victim(path: str, point: str) -> None:
    os.environ["DQX_CRASH_AT"] = point
    asyncio.run(journey(Path(path), 1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=100)
    args = parser.parse_args()
    mp.set_forkserver_preload(["tests.test_bots", "dqx.app.delegation"])
    for point in POINTS:
        for _ in range(args.runs):
            with TemporaryDirectory() as path:
                process = mp.get_context("forkserver").Process(
                    target=victim, args=(path, point)
                )
                process.start()
                process.join()
                assert process.exitcode == -signal.SIGKILL, point
                asyncio.run(journey(Path(path), 50))
        print(
            point,
            args.runs,
            "SIGKILL, 1 child, 1 delivery, 1 applied result",
            flush=True,
        )


if __name__ == "__main__":
    main()
