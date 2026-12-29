"""DQX: the durable Runtime, without its approval gate, driving the product's agent loop."""

import time
from collections.abc import Callable
from contextlib import aclosing
from functools import partial
from pathlib import Path

from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.model.client import Model
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Run

from .job import Job
from .model import Metered
from .review import reviewer
from .tools import OBSERVERS, Tools, reported


class _Clock:
    def __init__(self, ahead: float) -> None:
        self.ahead = ahead

    def now(self) -> float:
        return time.time() + self.ahead


async def _stop_when_reported(run: Run) -> str:
    """End on the accepted report, as every arm does, instead of asking for a farewell."""
    if reported(run.history(), run.turn.id):
        await run.reply([{"type": "text", "text": "Reported."}])
    return ""


async def run(
    job: Job,
    folder: Path,
    model: Model,
    tools: Tools,
    text: str,
    metered: Callable[[str, int], Metered],
) -> str:
    async with SQLiteStore(folder / "dqx", _Clock(job.clock_ahead)) as store:
        history = partial(store.thread_events, "bench", "main")
        tools.review = reviewer(job, folder, history, tools.world, metered)
        agent = ChatAgent(
            model,
            tools.definitions,
            system=job.system,
            checkpoint=_stop_when_reported,
        )
        executor = ToolExecutor(Registry(tools), folder / "workspace")
        observers = None if job.arm == "dqx_asks" else OBSERVERS
        if job.arm == "dqx_told":
            # An ablation: the model is told, and no code stops its next write.
            setattr(Run, "_refusal", lambda *_: None)  # noqa: B010
        async with Runtime(store, agent, executor, observers=observers) as runtime:
            # The same request number after a restart finds the same Turn.
            turn, _ = await runtime.submit("bench", "main", "task", text)
            async with aclosing(runtime.subscribe("bench", 0)) as events:
                async for event in events:
                    if not isinstance(event, Event) or event.turn != turn.id:
                        continue
                    if event.type == "turn.waiting":
                        return "asked"
                    if event.type == "turn.failed":
                        return event.data["error"]["code"]
                    if event.type == "turn.succeeded":
                        done = reported(await history(), turn.id)
                        return "reported" if done else "silent"
    raise RuntimeError("The event stream ended before the turn did")
