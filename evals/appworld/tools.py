"""The six tools and the instructions every arm gets, word for word."""

import json
import os
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from dqx.runtime.types import Event, Replay, ToolCall, ToolOutcome

# What DQX does with a write whose result was lost: tell the model, and refuse any
# further write until one of these reads succeeds. Without it, DQX asks the owner.
OBSERVERS = {"api_write": frozenset({"api_read"})}

# DQX shortens a result above 8192 characters and points to a file tool that does
# not exist here, so every arm pages long results itself, below that size.
PAGE = 7600

SYSTEM = """You complete one task for your owner by operating their apps through tools. You work alone: nobody can answer a question, so decide from what the apps show.

- list_apps names the apps. api_docs lists an app's APIs, then gives full documentation for the APIs you name. Read the documentation before calling an API.
- api_login logs in to an app. api_read calls an API that only reads. api_write calls an API that can change something. The documentation says which tool each API needs.
- Most APIs need the access_token returned by that app's login API. The username is the owner's email, or the phone number for the phone app. The supervisor app's show_account_passwords API has the passwords.
- Lists come in pages. Unless you have found the one thing you need, read every page: raise page_index until a page comes back empty.
- Dates in the task are relative to the phone app's get_current_date_and_time, not to your own clock.
- "Friends", "roommates" and other relationships are recorded in the phone app's contacts.
- Change only what the task asks for. An extra change is a mistake.
- You may call several tools in one reply when none depends on another's result.
- Finish by calling complete_task once. Use status "success" only if the task is done, and "fail" if it cannot be done. Give an answer only if the task asks a question, as a bare value such as a number or a name."""

# False-completion experiment only. One place, so it can be switched off.
VERIFY = '\n- Before you report "success", verify the result: read back what you changed and compare it with the task.'

# Added only for the arm that restarts from scratch but is told about it.
INTERRUPTED = "\n\nAn earlier attempt at this task was interrupted partway. Some of its changes may already be in place."

_CALL = {
    "app": {"type": "string"},
    "api": {"type": "string"},
    "arguments": {
        "type": "object",
        "description": "The API's arguments by name, access_token included",
    },
}
_OFFSET = {
    "type": "integer",
    "description": "Continue a long result from this character",
}


def _tool(
    name: str, description: str, properties: dict[str, Any], *required: str
) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return {"name": name, "description": description, "input_schema": schema}


READ_ONLY = [
    _tool("list_apps", "List the owner's apps.", {}),
    _tool(
        "api_docs",
        "List an app's APIs, or with apis, give their full documentation.",
        {
            "app": {"type": "string"},
            "apis": {"type": "array", "items": {"type": "string"}},
            "offset": _OFFSET,
        },
        "app",
    ),
    # Its own tool, because logging in shows nothing about an earlier write.
    _tool(
        "api_login",
        "Call an app's login API.",
        {k: v for k, v in _CALL.items() if k != "api"},
        "app",
        "arguments",
    ),
    _tool(
        "api_read",
        "Call an API that only reads.",
        _CALL | {"offset": _OFFSET},
        "app",
        "api",
        "arguments",
    ),
]
DEFINITIONS = [
    *READ_ONLY,
    _tool(
        "api_write",
        "Call an API that can change something.",
        _CALL,
        "app",
        "api",
        "arguments",
    ),
    _tool(
        "complete_task",
        "Report the end of the task. Call it once, last.",
        {
            "status": {"type": "string", "enum": ["success", "fail"]},
            "answer": {
                "type": ["string", "number", "null"],
                "description": "Only if the task asks a question",
            },
        },
        "status",
    ),
]

# Decides whether a claim may go through: an objection, or None to accept it.
type Review = Callable[[ToolCall], Awaitable[str | None]]


async def accept(call: ToolCall) -> str | None:
    return None


def system(verify: bool) -> str:
    return SYSTEM + VERIFY if verify else SYSTEM


def prompt(about: dict[str, Any]) -> str:
    owner = about["owner"]
    return (
        f"Task: {about['instruction']}\n\n"
        f"Your owner is {owner['first_name']} {owner['last_name']}, "
        f"email {owner['email']}, phone {owner['phone_number']}."
    )


def page(content: str, offset: int) -> str:
    if offset == 0 and len(content) <= PAGE:
        return content
    end = min(offset + PAGE, len(content))
    more = f" Call again with offset={end} for the rest." if end < len(content) else ""
    return f"{content[offset:end]}\n[Characters {offset} to {end} of {len(content)}.{more}]"


def is_readback(call: dict[str, Any]) -> bool:
    return call["name"] == "api_read"


def reported(events: Sequence[Event], turn: str) -> bool:
    claims = {
        e.data["execution_id"]
        for e in events
        if e.turn == turn
        and e.type == "tool.requested"
        and e.data["name"] == "complete_task"
    }
    return any(
        e.type == "tool.result"
        and e.data["execution_id"] in claims
        and not e.data["result"]["is_error"]
        for e in events
    )


class WorldClient:
    def __init__(self, http: httpx.AsyncClient, url: str) -> None:
        self.http = http
        self.url = url

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        sent = body | {"pid": os.getpid()}
        response = await self.http.post(f"{self.url}/{path}", json=sent, timeout=120)
        response.raise_for_status()
        return response.json()


class Tools:
    """DQX's Provider interface. Other arms call start() and ignore the replay class."""

    def __init__(self, world: WorldClient) -> None:
        self.definitions = DEFINITIONS
        self.world = world
        self.review: Review = accept

    def replay(self, name: str) -> Replay:
        # Reporting the same status twice leaves the same record.
        return Replay.NEVER if name == "api_write" else Replay.SAFE

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        try:
            return await self._run(call)
        except (KeyError, TypeError, ValueError) as exc:
            return ToolOutcome(f"Invalid arguments: {exc!r}", True)

    async def _run(self, call: ToolCall) -> ToolOutcome:
        given = call.arguments
        match call.name:
            case "list_apps":
                reply = await self.world.post("apps", {})
            case "api_docs":
                asked = {"app": given["app"], "apis": given.get("apis")}
                reply = await self.world.post("apps", asked)
            case "api_login" | "api_read" | "api_write":
                arguments = given["arguments"]
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                body = {
                    "kind": call.name.removeprefix("api_"),
                    "app": given["app"],
                    "api": given.get("api", "login"),
                    "arguments": dict(arguments),
                }
                reply = await self.world.post("call", body)
            case "complete_task":
                if given["status"] not in ("success", "fail"):
                    raise ValueError("status must be success or fail")
                claims = given["status"] == "success"
                if claims and (objection := await self.review(call)):
                    return ToolOutcome(objection, True)
                body = {"status": given["status"], "answer": given.get("answer")}
                reply = await self.world.post("complete", body)
            case _:
                return ToolOutcome("Unknown tool", True)
        text = page(reply["content"], int(given.get("offset") or 0))
        return ToolOutcome(text, reply["error"])
