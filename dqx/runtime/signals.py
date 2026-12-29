import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .events import append
from .types import RequestIdConflict, Turn

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals(
    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, turn TEXT NOT NULL,
    kind TEXT NOT NULL, request_id TEXT NOT NULL, payload TEXT NOT NULL, consumed INTEGER,
    created_at REAL NOT NULL, UNIQUE(session,request_id)
);
CREATE INDEX IF NOT EXISTS signals_open ON signals(turn) WHERE consumed IS NULL;
"""


def previous(
    db: sqlite3.Connection, session: str, request_id: str, payload: dict[str, Any]
) -> str | None:
    row = db.execute(
        "SELECT turn,payload FROM signals WHERE session=? AND request_id=?",
        (session, request_id),
    ).fetchone()
    if not row:
        return None
    if json.loads(row["payload"]) != payload:
        raise RequestIdConflict
    return row["turn"]


def accept(
    db: sqlite3.Connection,
    turn: Turn,
    kind: str,
    request_id: str,
    payload: dict[str, Any],
    consumed: int | None = None,
) -> None:
    db.execute(
        """INSERT INTO signals(session,turn,kind,request_id,payload,consumed,created_at)
        VALUES (?,?,?,?,?,?,?)""",
        (
            turn.session,
            turn.id,
            kind,
            request_id,
            json.dumps(payload),
            consumed,
            turn.updated_at,
        ),
    )
    if kind in {"steer", "cancel"}:
        append(
            db,
            turn,
            "signal.received",
            {"kind": kind, "request_id": request_id, "payload": payload},
        )


def pending(db: sqlite3.Connection, turn: Turn, kind: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM signals WHERE turn=? AND kind=? AND consumed IS NULL",
            (turn.id, kind),
        ).fetchone()
        is not None
    )


def unanswered(db: sqlite3.Connection, turn: Turn) -> bool:
    # A crash after consumption can still leave the owner's question unanswered.
    return (
        db.execute(
            """SELECT 1 FROM signals WHERE turn=? AND kind='steer' AND
               (consumed IS NULL OR consumed > coalesce((
                   SELECT max(id) FROM events WHERE turn=? AND type='message.committed'
                   AND json_extract(data,'$.role')='assistant'
                ),0))""",
            (turn.id, turn.id),
        ).fetchone()
        is not None
    )


def consume(db: sqlite3.Connection, turn: Turn, row: sqlite3.Row) -> None:
    event = append(
        db,
        turn,
        "signal.consumed",
        {"kind": row["kind"], "request_id": row["request_id"]},
    )
    db.execute("UPDATE signals SET consumed=? WHERE id=?", (event, row["id"]))


def awake(db: sqlite3.Connection, turn: Turn) -> bool:
    """Consume every pending wake. One left behind would end a later wait."""
    wakes = db.execute(
        "SELECT * FROM signals WHERE turn=? AND kind='wake' AND consumed IS NULL",
        (turn.id,),
    ).fetchall()
    for row in wakes:
        consume(db, turn, row)
    return bool(wakes)


def inbox(db: sqlite3.Connection, turn: Turn) -> bool:
    rows = db.execute(
        "SELECT * FROM signals WHERE turn=? AND kind='steer' AND consumed IS NULL ORDER BY id",
        (turn.id,),
    ).fetchall()
    for row in rows:
        consume(db, turn, row)
        text = json.loads(row["payload"])["text"]
        append(
            db,
            turn,
            "message.committed",
            {
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "origin": "owner",
            },
        )
    return bool(rows)


def command(
    db: sqlite3.Connection,
    session: str,
    key: str,
    payload: dict[str, Any],
    now: float,
    write: Callable[[], int],
    kind: str = "owner",
) -> dict[str, Any]:
    if previous(db, session, key, payload) is not None:
        receipt = db.execute(
            "SELECT consumed FROM signals WHERE session=? AND request_id=?",
            (session, key),
        ).fetchone()[0]
    else:
        receipt = write()
        db.execute(
            """INSERT INTO signals(session,turn,kind,request_id,payload,consumed,created_at)
            VALUES(?,'',?,?,?,?,?)""",
            (session, kind, key, json.dumps(payload), receipt, now),
        )
    return json.loads(
        db.execute("SELECT data FROM events WHERE id=?", (receipt,)).fetchone()[0]
    )


def received(db: sqlite3.Connection, session: str, key: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM signals WHERE session=? AND request_id=?", (session, key)
        ).fetchone()
        is not None
    )
