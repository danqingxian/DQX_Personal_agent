import json
import sqlite3
from typing import Any
from uuid import uuid4

from dqx.harness.memory import Memory, entry
from dqx.runtime.events import select
from dqx.runtime.types import Event, InvalidCommand, ResourceMissing

from .commands import command, emit


class Conflict(Exception):
    pass


# How long an answer about a source keeps counting. A muted source stays muted; one
# that was merely not useful gets another chance once its answers are this old.
_COUNTS = 30 * 86400


def reactions(
    db: sqlite3.Connection, session: str, source: str, now: float | None = None
) -> tuple[str, ...]:
    """What the owner said about a source, oldest first; `now` leaves out stale answers."""
    deliveries = {
        row["id"]
        for row in select(
            db, "notify.delivered", session=session, match=("source", source)
        )
    }
    matching = {
        r[0]
        for r in db.execute(
            "SELECT id,json_extract(source,'$.events[0]') FROM memories WHERE status='active' AND kind='feedback'"
        )
        if r[1] in deliveries
    }
    reactions = [
        data
        for r in select(db, "notify.feedback", session=session)
        if (data := json.loads(r["data"]))["reaction"] == "never"
        or now is None
        or r["at"] > now - _COUNTS
    ]
    return tuple(d["reaction"] for d in reactions if d["memory"] in matching)


def adoption(events: list[Event]) -> float | None:
    delivered = {e.data["id"] for e in events if e.type == "notify.delivered"}
    useful = {
        e.data["id"]
        for e in events
        if e.type == "notify.feedback" and e.data["reaction"] == "useful"
    }
    return len(delivered & useful) / len(delivered) if delivered else None


def _save(
    db: sqlite3.Connection, bot: str, delivery: sqlite3.Row, reaction: str, now: float
) -> int:
    data = json.loads(delivery["data"])
    session = delivery["session"]
    event = delivery["id"]
    source = {
        "session": session,
        "thread": "main",
        "events": [event, event],
        "origin": "owner",
    }
    text = f"Notifications from {data['source']}: {reaction}"
    key = uuid4().hex
    row = db.execute(
        """INSERT INTO memories(id,bot,kind,text,source,status,created_at,updated_at)
    VALUES(?,?,'feedback',?,?,'active',?,?) RETURNING *""",
        (key, bot, text, json.dumps(source), now, now),
    ).fetchone()
    emit(db, session, "main", "memory.changed", entry(row), now)
    return emit(
        db,
        session,
        "main",
        "notify.feedback",
        {"id": data["id"], "reaction": reaction, "memory": key},
        now,
    )


async def react(
    memory: Memory, key: str, request: str, reaction: str
) -> dict[str, Any]:
    if reaction not in ("useful", "not_useful", "never"):
        raise InvalidCommand

    def save(db: sqlite3.Connection) -> dict[str, Any]:
        delivery = select(db, "notify.delivered", match=("id", key)).fetchone()
        if not delivery:
            raise ResourceMissing(key)
        now = memory.store.clock.now()

        def write() -> int:
            if select(db, "notify.feedback", match=("id", key)).fetchone():
                raise Conflict
            return _save(db, memory.bot, delivery, reaction, now)

        return command(
            db,
            delivery["session"],
            request,
            {"notification": key, "reaction": reaction},
            now,
            write,
        )

    return await memory.store.transaction(save)


async def expire(memory: Memory) -> None:
    def run(db: sqlite3.Connection) -> None:
        now = memory.store.clock.now()
        seen = {json.loads(r["data"])["id"] for r in select(db, "notify.feedback")}
        for delivery in select(db, "notify.delivered"):
            if (
                delivery["at"] > now - 86400
                or json.loads(delivery["data"])["id"] in seen
            ):
                continue
            _save(db, memory.bot, delivery, "ignored", now)

    await memory.store.transaction(run)
