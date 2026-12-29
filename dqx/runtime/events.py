import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .types import Turn

type Observer = Callable[[sqlite3.Connection, Turn, str, dict[str, Any]], None]


class Connection(sqlite3.Connection):
    """Synchronous projections participate in the event transaction."""

    observers: list[Observer]


def append(db: sqlite3.Connection, turn: Turn, kind: str, data: dict[str, Any]) -> int:
    if isinstance(db, Connection):
        for observe in db.observers:
            observe(db, turn, kind, data)
    cursor = db.execute(
        "INSERT INTO events(session,thread,turn,type,at,data) VALUES (?,?,?,?,?,?)",
        (turn.session, turn.thread, turn.id, kind, turn.updated_at, json.dumps(data)),
    )

    assert cursor.lastrowid is not None
    return cursor.lastrowid


def emit(
    db: sqlite3.Connection,
    session: str,
    thread: str,
    kind: str,
    data: dict[str, Any],
    now: float,
) -> int:
    event = db.execute(
        "INSERT INTO events(session,thread,type,at,data) VALUES(?,?,?,?,?)",
        (session, thread, kind, now, json.dumps(data)),
    )
    assert event.lastrowid is not None
    return event.lastrowid


def cursor(db: sqlite3.Connection, session: str) -> int:
    """Last committed event visible in the caller's snapshot transaction."""
    return db.execute(
        "SELECT coalesce(max(id),0) FROM events WHERE session=?", (session,)
    ).fetchone()[0]


def select(
    db: sqlite3.Connection,
    *kinds: str,
    turn: str | None = None,
    session: str | None = None,
    after_id: int | None = None,
    since: float | None = None,
    before: float | None = None,
    match: tuple[str, str] | None = None,
    latest: bool = False,
    recent: int | None = None,
    succeeded: bool = False,
) -> sqlite3.Cursor:
    """Read in commit order. latest/recent select the newest rows, newest first."""
    clauses = ["type IN (" + ",".join("?" for _ in kinds) + ")"]
    params: list[object] = list(kinds)
    for column, value in (
        ("turn=?", turn),
        ("session=?", session),
        ("id>?", after_id),
        ("at>=?", since),
        ("at<?", before),
    ):
        if value is not None:
            clauses.append(column)
            params.append(value)
    if match:
        clauses.append("json_extract(data,?)=?")
        params.extend(("$." + match[0], match[1]))
    if succeeded:
        clauses.append("turn IN (SELECT id FROM turns WHERE status='SUCCEEDED')")
    if recent is not None:
        if latest or type(recent) is not int or recent <= 0:
            raise ValueError("Use latest or a positive recent count")
        params.append(recent)
        order = " DESC LIMIT ?"
    else:
        order = " DESC LIMIT 1" if latest else ""
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(
        "SELECT * FROM events WHERE " + " AND ".join(clauses) + " ORDER BY id" + order,
        params,
    )


def payload(db: sqlite3.Connection, key: int) -> str:
    return db.execute("SELECT data FROM events WHERE id=?", (key,)).fetchone()[0]
