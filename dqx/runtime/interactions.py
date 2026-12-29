import json
import sqlite3
from dataclasses import asdict
from typing import Any
from uuid import uuid4

from dqx.runtime.types import InvalidCommand, ResourceMissing

from . import signals, tools
from .events import append
from .types import (
    Approval,
    Deferred,
    InteractionAlreadyAnswered,
    ToolCall,
    ToolOutcome,
    ToolState,
    Turn,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS interactions(
    id TEXT PRIMARY KEY, turn TEXT NOT NULL, execution_id TEXT, kind TEXT NOT NULL,
    prompt TEXT NOT NULL, status TEXT NOT NULL, answer TEXT, deadline REAL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS interactions_call ON interactions(turn,execution_id);
"""


def get(db: sqlite3.Connection, interaction: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM interactions WHERE id=?", (interaction,)).fetchone()
    if not row:
        raise ResourceMissing(interaction)
    return row


def mark(
    db: sqlite3.Connection,
    turn: Turn,
    call: ToolCall,
    state: ToolState,
    result: ToolOutcome | None = None,
    *,
    approval: Approval | None = None,
) -> None:
    tools.change(db, call, state, result, turn.updated_at)
    data: dict[str, Any] = {"execution_id": call.execution_id, "state": state}
    if result:
        append(db, turn, "tool.result", data | {"result": asdict(result)})
        return
    if state == ToolState.RUNNING:
        append(db, turn, "tool.started", data)
        return
    prompt = {"name": call.name, "arguments": call.arguments}
    if state == ToolState.UNKNOWN:
        append(db, turn, "tool.unknown", data)
        kind, deadline = "reconcile", None
    elif approval is not None:
        kind, deadline = "approval", turn.updated_at + 86400
        if approval.expires_at is not None:
            deadline = min(deadline, approval.expires_at)
        prompt["policy"] = approval.policy
        if approval.target:
            prompt["target"] = approval.target
    else:
        raise ValueError("Approval requires a policy")
    request(db, turn, call, uuid4().hex, kind, prompt, deadline, data)


def defer(
    db: sqlite3.Connection, turn: Turn, call: ToolCall, outcome: Deferred
) -> None:
    tools.change(db, call, ToolState.WAITING, None, turn.updated_at)
    db.execute(
        "UPDATE tool_runs SET handle=? WHERE execution_id=?",
        (outcome.handle, call.execution_id),
    )
    request(
        db,
        turn,
        call,
        call.execution_id,
        outcome.kind,
        outcome.prompt,
        None,
        {"execution_id": call.execution_id, "state": "WAITING"},
    )


def request(
    db: sqlite3.Connection,
    turn: Turn,
    call: ToolCall,
    interaction: str,
    kind: str,
    prompt: dict[str, Any],
    deadline: float | None,
    data: dict[str, Any],
) -> None:
    # A synchronous observer can bind an approval to a shorter-lived grant.
    card = dict(data, id=interaction, kind=kind, deadline=deadline, prompt=prompt)
    append(db, turn, "interaction.requested", card)
    db.execute(
        """INSERT INTO interactions(id,turn,execution_id,kind,prompt,status,deadline,created_at)
                  VALUES (?,?,?,?,?,'open',?,?)""",
        (
            interaction,
            turn.id,
            call.execution_id,
            kind,
            json.dumps(prompt),
            card["deadline"],
            turn.updated_at,
        ),
    )


def refused(db: sqlite3.Connection, session: str) -> list[dict[str, str]]:
    """Calls the owner turned down or left past their deadline, by turn and call.

    A finished Turn's runs leave the snapshot, and its tool results only say is_error,
    so without this a client reloaded later could not tell a refusal from a failure.
    """
    rows = db.execute(
        """SELECT t.turn,t.call_id,i.status,i.answer FROM tool_runs t
        JOIN turns u ON t.turn=u.id
        JOIN interactions i ON i.rowid=(
            SELECT MAX(rowid) FROM interactions WHERE execution_id=t.execution_id)
        WHERE u.session=? AND t.state=? ORDER BY t.rowid""",
        (session, ToolState.DENIED),
    )
    out = []
    for row in rows:
        decision = json.loads(row["answer"])["decision"] if row["answer"] else None
        how = "expired" if row["status"] == "expired" else decision
        if how in ("expired", "deny"):
            out.append({"turn": row["turn"], "call_id": row["call_id"], "how": how})
    return out


def waiting(db: sqlite3.Connection, turn: str) -> dict[str, Any]:
    return dict(
        db.execute(
            """SELECT i.kind,i.id AS interaction,i.deadline FROM interactions i
        JOIN tool_runs t ON i.execution_id=t.execution_id
        WHERE i.turn=? AND t.result IS NULL
        ORDER BY i.status='open' DESC,i.rowid DESC LIMIT 1""",
            (turn,),
        ).fetchone()
    )


def respond(
    db: sqlite3.Connection,
    turn: Turn,
    card: sqlite3.Row,
    request_id: str,
    answer: dict[str, Any],
    *,
    internal: bool = False,
) -> dict[str, Any]:
    payload = {"interaction": card["id"], "answer": answer}
    receipt = {
        "session": turn.session,
        "turn": turn.id,
        "request_id": request_id,
        "kind": "answer",
    }
    if signals.previous(db, turn.session, request_id, payload):
        return receipt
    if card["status"] != "open" or (
        card["deadline"] is not None and turn.updated_at >= card["deadline"]
    ):
        raise InteractionAlreadyAnswered
    options = {
        "approval": {"approve", "deny"},
        "reconcile": {"happened", "did_not_happen"},
        "handoff": {"done"},
    }
    if (
        not isinstance(answer.get("decision"), str)
        or answer.get("decision")
        not in ({"result"} if internal else options.get(card["kind"], set()))
        or not isinstance(answer.get("note", ""), str)
    ):
        raise InvalidCommand("invalid answer")
    db.execute(
        "UPDATE interactions SET status='answered',answer=? WHERE id=?",
        (json.dumps(answer), card["id"]),
    )
    signals.accept(db, turn, "answer", request_id, payload)
    append(
        db,
        turn,
        "interaction.resolved",
        {"id": card["id"], "answer": answer, "request_id": request_id},
    )
    return receipt


def expire_approvals(db: sqlite3.Connection, scope: str, now: float) -> None:
    """Invalidate a grant even if its first attempt still needs reconciliation."""
    db.execute(
        """UPDATE interactions SET deadline=min(deadline,?)
        WHERE kind='approval' AND json_extract(prompt,'$.scope')=?
        AND execution_id IN (SELECT execution_id FROM tool_runs
            WHERE state IN ('AWAITING_APPROVAL','RUNNING','UNKNOWN'))""",
        (now, scope),
    )


def _grant_expired(card: sqlite3.Row, now: float) -> bool:
    return (
        card["kind"] == "approval"
        and now >= card["deadline"]
        and bool(json.loads(card["prompt"]).get("scope"))
    )


def resolve(db: sqlite3.Connection, turn: Turn, call: ToolCall) -> bool:
    cards = db.execute(
        "SELECT * FROM interactions WHERE execution_id=? ORDER BY rowid DESC",
        (call.execution_id,),
    ).fetchall()
    if not cards:
        return False  # The model was told and looks for itself.
    card = cards[0]
    if card["status"] == "open":
        if card["deadline"] is None or card["deadline"] > turn.updated_at:
            return False
        db.execute("UPDATE interactions SET status='expired' WHERE id=?", (card["id"],))
        append(db, turn, "interaction.resolved", {"id": card["id"], "expired": True})
        mark(db, turn, call, ToolState.DENIED, ToolOutcome("Approval expired", True))
        return False
    signal = db.execute(
        """SELECT * FROM signals WHERE turn=? AND kind='answer' AND consumed IS NULL
        AND json_extract(payload,'$.interaction')=?""",
        (turn.id, card["id"]),
    ).fetchone()
    signals.consume(db, turn, signal)
    answer = json.loads(card["answer"])
    match answer["decision"]:
        case "approve" if _grant_expired(card, turn.updated_at):
            mark(
                db, turn, call, ToolState.DENIED, ToolOutcome("Approval expired", True)
            )
            return False
        case "result":
            result = ToolOutcome(**answer["result"])
            mark(
                db,
                turn,
                call,
                ToolState.FAILED if result.is_error else ToolState.SUCCEEDED,
                result,
            )
            return False
        case "deny":
            mark(db, turn, call, ToolState.DENIED, ToolOutcome("Approval denied", True))
            return False
        case "happened":
            mark(
                db,
                turn,
                call,
                ToolState.SUCCEEDED,
                ToolOutcome(answer.get("note") or "Confirmed by owner"),
            )
            return False
        case "did_not_happen":
            # Confirming an earlier outcome is still useful after revocation.
            # Retrying, however, needs the original grant to still be live.
            if any(_grant_expired(c, turn.updated_at) for c in cards):
                mark(
                    db,
                    turn,
                    call,
                    ToolState.FAILED,
                    ToolOutcome("Approval expired. No retry.", True),
                )
                return False
            if sum(c["kind"] == "reconcile" for c in cards) > 1:
                mark(
                    db,
                    turn,
                    call,
                    ToolState.FAILED,
                    ToolOutcome("Retry limit reached", True),
                )
                return False
            tools.change(db, call, ToolState.PENDING, None, turn.updated_at)
    mark(db, turn, call, ToolState.RUNNING)
    return True


def open_cards(db: sqlite3.Connection, session: str) -> list[dict[str, Any]]:
    rows = db.execute(
        """SELECT i.id,i.turn,i.execution_id,i.kind,i.prompt,i.deadline
      FROM interactions i JOIN turns t ON i.turn=t.id
      WHERE t.session=? AND i.status='open' ORDER BY i.rowid""",
        (session,),
    )
    return [dict(r) | {"prompt": json.loads(r["prompt"])} for r in rows]
