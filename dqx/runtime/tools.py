import json
import sqlite3
from dataclasses import asdict
from typing import Any

from .types import Block, Replay, ToolCall, ToolOutcome, ToolState, tool_transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_runs (
    execution_id TEXT PRIMARY KEY, turn TEXT NOT NULL, call_id TEXT NOT NULL,
    name TEXT NOT NULL, arguments TEXT NOT NULL, replay TEXT NOT NULL,
    state TEXT NOT NULL, handle TEXT, result TEXT, applied INTEGER,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE (turn, call_id)
);
"""


def insert(db: sqlite3.Connection, call: ToolCall, now: float) -> None:
    db.execute(
        """INSERT INTO tool_runs(execution_id,turn,call_id,name,arguments,replay,state,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            call.execution_id,
            call.turn,
            call.call_id,
            call.name,
            json.dumps(call.arguments),
            call.replay,
            call.state,
            now,
            now,
        ),
    )


def outstanding(db: sqlite3.Connection, turn: str) -> list[ToolCall]:
    rows = db.execute(
        "SELECT * FROM tool_runs WHERE turn=? AND applied IS NULL ORDER BY rowid",
        (turn,),
    )
    return [
        ToolCall(
            r["execution_id"],
            turn,
            r["call_id"],
            r["name"],
            json.loads(r["arguments"]),
            Replay(r["replay"]),
            ToolState(r["state"]),
        )
        for r in rows
    ]


def unanswered(db: sqlite3.Connection, turn: str) -> bool:
    """Whether an unknown outcome still waits for the owner to say what happened."""
    return (
        db.execute(
            "SELECT 1 FROM tool_runs WHERE turn=? AND applied IS NULL AND state=? AND result IS NULL",
            (turn, ToolState.UNKNOWN),
        ).fetchone()
        is not None
    )


def change(
    db: sqlite3.Connection,
    call: ToolCall,
    target: ToolState,
    result: ToolOutcome | None,
    now: float,
) -> None:
    state = db.execute(
        "SELECT state FROM tool_runs WHERE execution_id=? AND turn=?",
        (call.execution_id, call.turn),
    ).fetchone()[0]
    db.execute(
        "UPDATE tool_runs SET state=?,result=?,updated_at=? WHERE execution_id=?",
        (
            tool_transition(ToolState(state), target),
            json.dumps(asdict(result)) if result else None,
            now,
            call.execution_id,
        ),
    )


def results(db: sqlite3.Connection, turn: str) -> list[Block]:
    rows = db.execute(
        "SELECT call_id,result FROM tool_runs WHERE turn=? AND applied IS NULL ORDER BY rowid",
        (turn,),
    )
    blocks: list[Block] = []
    for row in rows:
        if row["result"] is None:
            return []
        blocks.append(
            {
                "type": "tool_result",
                "tool_use_id": row["call_id"],
                **json.loads(row["result"]),
            }
        )
    return blocks


def applied(db: sqlite3.Connection, turn: str, event: int) -> None:
    db.execute(
        "UPDATE tool_runs SET applied=? WHERE turn=? AND applied IS NULL", (event, turn)
    )


def active(db: sqlite3.Connection, session: str) -> list[dict[str, Any]]:
    rows = db.execute(
        """SELECT r.execution_id,r.turn,r.call_id,r.name,r.arguments,r.replay,r.state,r.result,r.applied
        FROM tool_runs r JOIN turns t ON r.turn=t.id
        WHERE t.session=? AND t.status IN ('RUNNING','WAITING') ORDER BY r.rowid""",
        (session,),
    )
    return [
        dict(r)
        | {
            "arguments": json.loads(r["arguments"]),
            "result": json.loads(r["result"]) if r["result"] else None,
        }
        for r in rows
    ]
