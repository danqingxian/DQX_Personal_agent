"""Commands outside a Turn reference their committed event as the receipt."""

import sqlite3
from typing import Any

from dqx.harness.deadline import deadline
from dqx.harness.powers import Power
from dqx.runtime.events import emit
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall

__all__ = ["LocalTools", "command", "deadline", "definition", "emit", "setup"]


def definition(
    name: str,
    description: str,
    fields: dict[str, str | tuple[str, ...]],
    *required: str,
    powers: list[Power] | None = None,
) -> dict[str, Any]:
    """A tool definition. A field given as a tuple of strings accepts only those values.

    powers is what the tool can still do once the reply is over: an empty list for
    nothing, None when that cannot be said.
    """

    # Listing the values lets the model pick one instead of spelling it out from the
    # description. The tools still check them: not every provider enforces a schema.
    def schema(kind: str | tuple[str, ...]) -> dict[str, Any]:
        if isinstance(kind, tuple):
            return {"type": "string", "enum": list(kind)}
        return {"type": kind}

    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {k: schema(v) for k, v in fields.items()},
            "required": list(required),
            "additionalProperties": False,
        },
        "powers": powers,
    }


class LocalTools:
    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> None:
        return None


async def setup(store: SQLiteStore) -> None:
    from . import items, outbox, plans, timers, watches

    def create(db: sqlite3.Connection) -> None:
        for schema in (
            items.SCHEMA,
            plans.SCHEMA,
            timers.SCHEMA,
            outbox.SCHEMA,
            watches.SCHEMA,
        ):
            db.execute(schema)

    await store.transaction(create)
