import json
from typing import Any

from dqx.runtime.types import Fenced, Replay, ToolCall, ToolOutcome

from .memory import (
    KINDS,
    Memory,
    credentials,
    current_run,
    owner_text,
    quoted,
    render,
)
from .powers import Power

_REMEMBER = (
    "Save a durable memory and return its id. First decide how it relates to what is already saved. "
    "When the owner corrects something or changes their mind, name the outdated ids in replaces, so only the new one counts from now on. "
    "When it holds only for a while (这周, 今天先, until Friday), give until and leave the standing one alone: it comes back by itself. "
    "When it holds only in one situation (工作邮件, 和家人聊天时), name that in applies, and rules for other situations stay. "
    "The answer may list related memories. If the new one makes any of them untrue, call remember again with the same kind and text plus their ids in replaces. "
    "Never store passwords, codes or keys, nor a note that one was given. Tell the owner you did not and why."
)
_FORGET = (
    "Stop using a memory, by its id. The conversation it came from stays in the history: "
    "only the owner can erase that, in settings under 记忆."
)
_TOOLS = {
    "remember": (
        _REMEMBER,
        ["kind", "text"],
        [Power.REMEMBER],
    ),
    "recall": (
        "Search active memories for relevant facts and their ids.",
        ["query"],
        [],
    ),
    "forget": (
        _FORGET,
        ["id"],
        [],
    ),
}
_OPTIONAL: dict[str, dict[str, Any]] = {
    "replaces": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Ids of the memories this one makes untrue.",
    },
    "until": {
        "type": "string",
        "description": "Temporary only: the last day it holds, as 2027-02-12, "
        "or the moment it ends, as 2027-02-12T15:00:00+08:00.",
    },
    "applies": {
        "type": "string",
        "description": "The one situation it is about, in a few words.",
    },
}
_LONGEST = 60


def _fits(name: str, value: object) -> bool:
    if name == "replaces":
        return (
            isinstance(value, list)
            and len(value) <= 8
            and all(isinstance(x, str) and x.strip() for x in value)
        )
    return (
        isinstance(value, str)
        and bool(value.strip())
        and (name != "applies" or len(value) <= _LONGEST)
    )


class MemoryTools:
    def __init__(self, memory: Memory) -> None:
        self.memory = memory
        self.definitions: list[dict[str, Any]] = []
        for name, (description, keys, powers) in _TOOLS.items():
            properties: dict[str, Any] = {key: {"type": "string"} for key in keys}
            if name == "remember":
                properties |= {key: dict(value) for key, value in _OPTIONAL.items()}
                if memory.share:
                    properties["scope"] = {
                        "type": "string",
                        "enum": ["private", "shared"],
                    }
                properties["kind"]["enum"] = sorted(KINDS)
            self.definitions.append(
                {
                    "name": name,
                    "description": description,
                    "input_schema": {
                        "type": "object",
                        "properties": properties,
                        "required": keys,
                        "additionalProperties": False,
                    },
                    "powers": powers,
                }
            )

    def replay(self, name: str) -> Replay:
        return Replay.SAFE if name in _TOOLS else Replay.NEVER

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        args = call.arguments
        optional: set[str] = set()
        if call.name == "remember":
            optional = set(_OPTIONAL) | ({"scope"} if self.memory.share else set())
        if (
            call.name not in _TOOLS
            or args.keys() - optional != set(_TOOLS[call.name][1])
            or args.get("scope", "private") not in ("private", "shared")
            or not all(_fits(name, value) for name, value in args.items())
        ):
            return ToolOutcome("Invalid memory tool or arguments", True)
        try:
            return await {
                "remember": self.remember,
                "recall": self.recall,
                "forget": self.forget,
            }[call.name](call)
        except Fenced:
            raise
        except KeyError:
            return ToolOutcome("Memory not found", True)
        except ValueError as exc:
            return ToolOutcome(str(exc) or "Invalid memory arguments", True)

    async def remember(self, call: ToolCall) -> ToolOutcome:
        a = call.arguments
        # The model can reword around a value, so look for what the owner stated.
        said = owner_text(current_run.get().history())
        noted = a["text"] + "\n" + a.get("applies", "")
        if any(v in noted for v in credentials(said + "\n" + noted)):
            return ToolOutcome(
                "Not saved. Memory never holds passwords, codes or keys. "
                "Say so plainly, without repeating the value.",
                True,
            )
        target = (
            Memory(self.memory.store, "shared")
            if a.get("scope") == "shared"
            else self.memory
        )
        applies = a.get("applies")
        key = await target.remember(
            current_run.get(),
            call.execution_id,
            a["kind"],
            a["text"],
            replaces=a.get("replaces", ()),
            until=a.get("until"),
            applies=applies.strip() if applies else None,
        )
        # A temporary memory leaves the others alone, and a call that names what it
        # replaces has already looked at them.
        if a.get("until") or "replaces" in a:
            return ToolOutcome(key)
        related = await target.related(key, a["text"])
        if not related:
            return ToolOutcome(key)
        rows = [quoted(row, "id", "kind", "text") for row in related]
        return ToolOutcome(
            f"{key}\nSaved. These are saved too. If the new one makes any of them untrue, call remember "
            "again with the same kind and text plus replaces. Leave alone what is still true.\n"
            + json.dumps(rows, ensure_ascii=False)
        )

    async def recall(self, call: ToolCall) -> ToolOutcome:
        rows = await self.memory.recall(call.arguments["query"])
        await current_run.get().record(
            "memory.recalled",
            {
                "external": any(r["source"]["origin"] == "external" for r in rows),
                "execution_id": call.execution_id,
                "ids": [r["id"] for r in rows],
            },
        )
        return ToolOutcome(render(rows) if rows else "No matching memories")

    async def forget(self, call: ToolCall) -> ToolOutcome:
        await self.memory.forget(
            current_run.get(), call.execution_id, call.arguments["id"]
        )
        return ToolOutcome("Forgotten")
