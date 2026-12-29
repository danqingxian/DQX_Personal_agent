"""A plain tool loop with its history in memory. Also runs the read-only verifier."""

import asyncio
from pathlib import Path
from typing import Any

from dqx.model.client import Model
from dqx.runtime.types import Block, Message, Replay, ToolCall, ToolOutcome

from .job import Job
from .model import ask
from .tools import Tools


def as_call(block: Block) -> ToolCall:
    return ToolCall(
        block["id"], "task", block["id"], block["name"], block["input"], Replay.NEVER
    )


def result(call_id: str, outcome: ToolOutcome) -> Block:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": outcome.content,
        "is_error": outcome.is_error,
    }


async def loop(
    model: Model,
    system: str,
    text: str,
    definitions: list[dict[str, Any]],
    tools: Tools,
    last: str,
) -> dict[str, Any] | None:
    """Run until the tool named last is accepted. Return its arguments, or None."""
    messages: list[Message] = [
        {"role": "user", "content": [{"type": "text", "text": text}]}
    ]
    while True:
        reply = await ask(model, system, messages, definitions)
        calls = [as_call(b) for b in reply.content if b["type"] == "tool_use"]
        if not calls:
            return None
        messages.append({"role": "assistant", "content": reply.content})
        # DQX runs one reply's calls together, so every arm does.
        outcomes = await asyncio.gather(*(tools.start(call) for call in calls))
        for call, outcome in zip(calls, outcomes, strict=True):
            if call.name == last and not outcome.is_error:
                return call.arguments
        pairs = zip(calls, outcomes, strict=True)
        messages.append(
            {"role": "user", "content": [result(c.call_id, o) for c, o in pairs]}
        )


async def run(job: Job, folder: Path, model: Model, tools: Tools, text: str) -> str:
    done = await loop(
        model, job.system, text, tools.definitions, tools, "complete_task"
    )
    return "reported" if done else "silent"
