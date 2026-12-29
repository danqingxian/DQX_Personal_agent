"""Four ways to treat a claim that the task is done. Only the last three can object."""

import os
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from dqx.model.client import ModelError
from dqx.runtime.types import Event, ToolCall, ToolOutcome, ToolState

from .job import Job
from .model import Metered
from .plain import loop
from .tools import (
    READ_ONLY,
    Review,
    Tools,
    WorldClient,
    accept,
    is_readback,
    prompt,
)

FROZEN = 75
BRANCHES = ("accept", "ask", "rule", "verify")
# After this many objections the verifier has had its say. The claim stands.
_OBJECTIONS = 2
_VERIFIER_STEPS = 25

_ASK = "Not reported yet. Are you sure the task is done? If so, report again."
_RULE = "Not reported yet: nothing was read after your last change. Read back what you changed, compare it with the task, then report again."
_VERIFIER = """You check whether a task was really done. Another agent worked on it in the owner's apps and claims success. You can only read. You do not see what it did, only the task, its reported answer and the apps as they are now.

- list_apps names the apps. api_docs lists an app's APIs, then gives full documentation for the APIs you name. api_login logs in to an app. api_read calls an API that only reads.
- Most APIs need the access_token returned by that app's login API. The username is the owner's email, or the phone number for the phone app. The supervisor app's show_account_passwords API has the passwords.
- Lists come in pages. Read every page you need.
- Dates in the task are relative to the phone app's get_current_date_and_time.
- Finish with verdict. Object only if you can name what is missing, wrong or extra. If you cannot tell, do not object."""
_VERDICT = {
    "name": "verdict",
    "description": "Give your verdict. Call it once, last.",
    "input_schema": {
        "type": "object",
        "properties": {
            "done": {"type": "boolean"},
            "problem": {"type": "string", "description": "What is missing or wrong"},
        },
        "required": ["done"],
    },
}


def unread_write(events: Sequence[Event], turn: str) -> bool:
    """Whether a write that may have taken effect has no successful read after it.

    A read counts only if it was requested once every write before it had
    settled: calls in one reply run together, in no promised order.
    """
    calls: dict[str, dict[str, Any]] = {}
    open_writes: set[str] = set()
    fresh: set[str] = set()
    unread = False
    for event in events:
        if event.turn != turn:
            continue
        data = event.data
        if event.type == "tool.requested":
            calls[data["execution_id"]] = data
            if data["name"] == "api_write":
                open_writes.add(data["execution_id"])
                fresh.clear()
            elif is_readback(data) and not open_writes:
                fresh.add(data["execution_id"])
        elif event.type == "tool.result":
            key = data["execution_id"]
            failed = data["state"] in (ToolState.FAILED, ToolState.DENIED)
            if calls[key]["name"] == "api_write":
                open_writes.discard(key)
                unread = unread or not failed
            elif key in fresh and not failed:
                unread = False
    return unread or bool(open_writes)


class _Verifier(Tools):
    """Read-only by construction: it has no tool that reaches a write."""

    def __init__(self, world: WorldClient) -> None:
        super().__init__(world)
        self.definitions = [*READ_ONLY, _VERDICT]

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name == "verdict":
            valid = isinstance(call.arguments.get("done"), bool)
            return ToolOutcome("Recorded." if valid else "done is required", not valid)
        if call.name not in {tool["name"] for tool in READ_ONLY}:
            return ToolOutcome("Unknown tool", True)
        return await super().start(call)


def reviewer(
    job: Job,
    folder: Path,
    history: Callable[[], Awaitable[Sequence[Event]]],
    world: WorldClient,
    metered: Callable[[str, int], Metered],
) -> Review:
    objections = 0

    async def freeze(call: ToolCall) -> str | None:
        await world.post("save", {"path": str(folder / "world")})
        # The claim stays in flight, as after a crash. Every branch recovers it.
        os._exit(FROZEN)

    async def sure(call: ToolCall) -> str | None:
        nonlocal objections
        objections += 1
        return _ASK if objections == 1 else None

    async def rule(call: ToolCall) -> str | None:
        # Siblings in this reply are committed already, so read the store itself.
        events = await history()
        return _RULE if unread_write(events, call.turn) else None

    async def verify(call: ToolCall) -> str | None:
        nonlocal objections
        if objection := await rule(call):
            return objection
        if objections >= _OBJECTIONS:
            return None
        text = prompt(await world.post("about", {}))
        text += f"\n\nReported answer: {call.arguments.get('answer')!r}"
        model = metered("verifier", _VERIFIER_STEPS)
        tools = _Verifier(world)
        try:
            verdict = await loop(
                model, _VERIFIER, text, tools.definitions, tools, "verdict"
            )
        except ModelError as exc:
            if exc.code != "step_limit":
                raise
            verdict = None
        if verdict is None or verdict["done"]:
            return None
        objections += 1
        problem = verdict.get("problem") or "It is not done."
        return f"Not reported yet. A read-only check found a problem: {problem} Look for yourself, fix it if it is real, then report again."

    return {
        "freeze": freeze,
        "accept": accept,
        "ask": sure,
        "rule": rule,
        "verify": verify,
    }[job.review]
