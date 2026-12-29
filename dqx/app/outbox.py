import json
import sqlite3
from functools import cache
from typing import Any, Literal

from dqx.runtime.crash import crashpoint
from dqx.runtime.events import payload, select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event

from .commands import emit
from .feedback import reactions

type Data = dict[str, Any]

SCHEMA = """CREATE TABLE IF NOT EXISTS outbox(
id TEXT PRIMARY KEY,session TEXT NOT NULL,channel TEXT NOT NULL,event INTEGER NOT NULL,
due REAL NOT NULL,delivered INTEGER REFERENCES events(id))"""


def queue(
    db: sqlite3.Connection, session: str, key: str, channel: str, event: int, due: float
) -> None:
    db.execute(
        "INSERT INTO outbox(id,session,channel,event,due) VALUES(?,?,?,?,?)",
        (key, session, channel, event, due),
    )


def pending(db: sqlite3.Connection, channel: str, now: float) -> list[Data]:
    rows = db.execute(
        "SELECT * FROM outbox WHERE channel=? AND delivered IS NULL AND due<=? ORDER BY due,rowid",
        (channel, now),
    )
    return [dict(row) | {"data": payload(db, row["event"])} for row in rows]


def deliverable(
    db: sqlite3.Connection, channel: Literal["web", "digest"], now: float
) -> list[Data]:
    """Drop queued notices whose source the owner has muted since, then list the rest.

    Runs in the delivery transaction, so a mute that lands while a digest is being
    sorted still holds."""
    rows = pending(db, channel, now)
    if (
        not rows
        or not select(db, "notify.feedback", match=("reaction", "never")).fetchone()
    ):
        return rows

    @cache
    def blocked(session: str, source: str) -> bool:
        return "never" in reactions(db, session, source)

    ready = []
    for row in rows:
        session = row["session"]
        source = json.loads(row["data"])["source"]
        if blocked(session, source) or (
            channel == "digest" and blocked(session, "digest")
        ):
            # Retain the decision and the owner's feedback, never a delivery receipt.
            db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
        else:
            ready.append(row)
    return ready


def deliver(
    db: sqlite3.Connection, session: str, notification: Data, now: float
) -> int:
    return emit(db, session, "main", "notify.delivered", notification, now)


async def drain(store: SQLiteStore) -> int:
    def send(db: sqlite3.Connection) -> int:
        now = store.clock.now()
        rows = deliverable(db, "web", now)
        for row in rows:
            data = json.loads(row["data"])
            message = {k: data[k] for k in ("item", "title", "summary", "source")}
            event = deliver(db, row["session"], message | {"id": row["id"]}, now)
            crashpoint("outbox.delivering")
            db.execute("UPDATE outbox SET delivered=? WHERE id=?", (event, row["id"]))
        return len(rows)

    count = await store.transaction(send)
    if count:
        crashpoint("outbox.delivered")
    return count


def notifications(events: list[Event], cursor: int) -> list[Data]:
    result: dict[str, Data] = {}
    for event in events:
        if event.id > cursor:
            break
        if event.type == "notify.delivered":
            result[event.data["id"]] = event.data | {"reaction": None}
        if event.type == "notify.feedback":
            result[event.data["id"]]["reaction"] = event.data["reaction"]
    return list(result.values())
