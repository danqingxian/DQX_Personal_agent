"""The loop on DQX. Each pass reads where it is from the event log."""

import json
import time
from collections.abc import Sequence
from typing import Any

from dqx.runtime.types import (
    Approval,
    Decision,
    Event,
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
    Turn,
)
from evals.upgrade.world import here, protected, use

world = here()
TOOL = world.write_v1


class Agent:
    async def run(self, run: Run) -> None:
        while not run.finished:
            await run.inbox()
            for call in unsettled(run):
                await once(run, "check", call)
                await once(run, "announce", call)
            await run.settle()
            if run.finished or await asleep(run):
                return
            reply = await world.model(run.turn.request_id, results(run), TOOL)
            await run.reply(blocks(reply))
            await run.refresh()


async def once(run: Run, step: str, call: dict[str, Any]) -> None:
    """Skip a step whose record is already in the log."""
    if recorded(run, step, call):
        return
    await world.step(step, call["arguments"])
    await run.record(f"{step}.done", {"execution_id": call["execution_id"]})
    await run.refresh()


def recorded(run: Run, step: str, call: dict[str, Any]) -> bool:
    return any(
        e.type == f"{step}.done" and e.data["execution_id"] == call["execution_id"]
        for e in run.history()
    )


def unsettled(run: Run) -> list[dict[str, Any]]:
    done = {e.data["execution_id"] for e in run.history() if e.type == "tool.result"}
    return [
        e.data
        for e in run.history()
        if e.type == "tool.requested" and e.data["execution_id"] not in done
    ]


def results(run: Run) -> list[dict[str, Any]]:
    return [
        json.loads(e.data["result"]["content"])
        for e in run.history()
        if e.type == "tool.result"
    ]


async def asleep(run: Run) -> bool:
    last = [e for e in run.history() if e.type == "tool.result"][-1:]
    for event in last:
        result = json.loads(event.data["result"]["content"])
        due = event.at + result.get("again_in", 0)
        if time.time() < due:
            world.caught(run.turn.request_id, "timer", len(results(run)))
            return await run.wait("timer", due)
    return False


def blocks(reply: dict[str, Any]) -> list[dict[str, Any]]:
    if call := reply["call"]:
        arguments = call["arguments"]
        return [
            {"type": "tool_use", "id": call["id"], "name": "write", "input": arguments}
        ]
    return [{"type": "text", "text": reply["text"]}]


class Tools:
    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        result = await use(TOOL, call.arguments)
        return ToolOutcome(json.dumps(result), "error" in result)


class Gate:
    def decide(self, call: ToolCall, turn: Turn, history: Sequence[Event]) -> Decision:
        if not protected(call.arguments):
            return "allow"
        world.ask(call.arguments, call.call_id)
        return Approval("always")
