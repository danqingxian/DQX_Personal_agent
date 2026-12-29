import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal, Self
from uuid import uuid4

from dqx.runtime.types import ResourceMissing

from . import interactions, signals, tools
from .events import Connection, Observer
from .events import append as _append
from .types import (
    Approval,
    Block,
    Clock,
    Deferred,
    Event,
    Fenced,
    Records,
    Snapshot,
    Stopped,
    ToolCall,
    ToolOutcome,
    ToolState,
    ToolWrite,
    Turn,
    TurnClosed,
    TurnStatus,
    is_open,
    transition,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, thread TEXT NOT NULL,
    turn TEXT, type TEXT NOT NULL, at REAL NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_turn ON events(turn, id);
CREATE INDEX IF NOT EXISTS events_session ON events(session, id);
CREATE INDEX IF NOT EXISTS events_thread ON events(session, thread, id);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, thread TEXT NOT NULL,
    request_id TEXT NOT NULL, status TEXT NOT NULL,
    runs INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    wait TEXT, error TEXT, lease_owner TEXT, epoch INTEGER NOT NULL DEFAULT 0, lease_expires REAL,
    UNIQUE(session, thread, request_id)
);
CREATE INDEX IF NOT EXISTS turns_open ON turns(session, thread, created_at)
    WHERE status IN ('QUEUED', 'RUNNING', 'WAITING');
"""
# Consecutive runs that committed nothing new, then all runs since the last wait.
_MAX_STALLED = 3
_MAX_RUNS = 100
_LEASE = 30
# A turn parked on a signal has nothing for a steer to change, so steers stay
# pending until its own signal or deadline wakes it.
_READY = """SELECT * FROM turns t
    WHERE (lease_expires IS NULL OR lease_expires<=:now) AND
        (status IN ('QUEUED','RUNNING') OR (status='WAITING' AND
            CASE WHEN json_extract(wait,'$.kind') IS 'signal' THEN
                EXISTS (SELECT 1 FROM signals WHERE turn=t.id AND kind='wake' AND consumed IS NULL) OR
                json_extract(wait,'$.deadline')<=:now
            ELSE
                EXISTS (SELECT 1 FROM signals WHERE turn=t.id AND kind<>'wake' AND consumed IS NULL) OR
                EXISTS (SELECT 1 FROM interactions WHERE turn=t.id AND status='open' AND deadline<=:now)
            END))
        AND NOT EXISTS (SELECT 1 FROM turns h WHERE h.session=t.session AND h.thread=t.thread
            AND h.status IN ('QUEUED','RUNNING','WAITING')
            AND h.rowid<t.rowid)"""


def _runs_since(db: sqlite3.Connection, turn: str, *marks: str) -> int:
    """How many runs a Turn has started since the last event of these types."""
    return db.execute(
        f"""SELECT count(*) FROM events WHERE turn=? AND type='turn.started'
        AND id>coalesce((SELECT max(id) FROM events WHERE turn=?
            AND type IN ({",".join("?" * len(marks))})),0)""",
        (turn, turn, *marks),
    ).fetchone()[0]


def _turn(row: sqlite3.Row) -> Turn:
    fields = {key: row[key] for key in Turn.__dataclass_fields__}
    fields["status"] = TurnStatus(fields["status"])
    for key in ("wait", "error"):
        if fields[key] is not None:
            fields[key] = json.loads(fields[key])
    return Turn(**fields)


def _events(db: sqlite3.Connection, where: str, *args: str | int) -> list[Event]:
    rows = db.execute(f"SELECT * FROM events WHERE {where} ORDER BY id", args)
    return [Event(**(dict(row) | {"data": json.loads(row["data"])})) for row in rows]


def _get(db: sqlite3.Connection, turn_id: str) -> Turn:
    row = db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
    if not row:
        raise ResourceMissing(turn_id)
    return _turn(row)


def forward(
    db: sqlite3.Connection,
    turn_id: str,
    request_id: str,
    kind: str,
    text: str | None,
    now: float,
) -> None:
    turn = replace(_get(db, turn_id), updated_at=now)
    if is_open(turn.status) and not signals.received(db, turn.session, request_id):
        signals.accept(
            db, turn, kind, request_id, {"turn": turn_id, "kind": kind, "text": text}
        )
        if kind == "cancel" and turn.status != TurnStatus.RUNNING:
            _cancel(db, turn)


def complete(
    db: sqlite3.Connection, interaction: str, key: str, result: ToolOutcome, now: float
) -> None:
    """Queue a trusted result for the next lease holder to apply."""
    card = interactions.get(db, interaction)
    current = replace(_get(db, card["turn"]), updated_at=now)
    interactions.respond(
        db,
        current,
        card,
        key,
        {"decision": "result", "result": asdict(result)},
        internal=True,
    )


def _change(db: sqlite3.Connection, turn: Turn, target: TurnStatus, now: float) -> Turn:
    status = transition(turn.status, target)
    db.execute(
        "UPDATE turns SET status=?, runs=runs+?, lease_expires=NULL, lease_owner=NULL, updated_at=?, wait=CASE WHEN ?='WAITING' THEN wait END WHERE id=?",
        (status, int(status == TurnStatus.RUNNING), now, status, turn.id),
    )
    return _get(db, turn.id)


def _close(db: sqlite3.Connection, turn: Turn) -> None:
    for row in db.execute(
        "SELECT * FROM signals WHERE turn=? AND consumed IS NULL", (turn.id,)
    ).fetchall():
        signals.consume(db, turn, row)
    for call in tools.outstanding(db, turn.id):
        if call.state == ToolState.RUNNING:
            tools.change(db, call, ToolState.UNKNOWN, None, turn.updated_at)
            _append(
                db,
                turn,
                "tool.unknown",
                {"execution_id": call.execution_id, "state": "UNKNOWN"},
            )
    for card in db.execute(
        "SELECT id FROM interactions WHERE turn=? AND status='open'", (turn.id,)
    ).fetchall():
        db.execute("UPDATE interactions SET status='expired' WHERE id=?", (card["id"],))
        _append(db, turn, "interaction.resolved", {"id": card["id"], "cancelled": True})


def _cancel(db: sqlite3.Connection, turn: Turn) -> None:
    _close(db, turn)
    _change(db, turn, TurnStatus.CANCELLED, turn.updated_at)
    _append(db, turn, "turn.cancelled", {})


def _wait(db: sqlite3.Connection, turn: Turn, wait: dict[str, Any]) -> None:
    db.execute("UPDATE turns SET wait=? WHERE id=?", (json.dumps(wait), turn.id))
    _change(db, turn, TurnStatus.WAITING, turn.updated_at)
    _append(db, turn, "turn.waiting", wait)


def has_open_turn(db: sqlite3.Connection, session: str, thread: str) -> bool:
    """Whether a new submission would queue behind work in this thread."""
    return (
        db.execute(
            "SELECT 1 FROM turns WHERE session=? AND thread=? AND status IN ('QUEUED','RUNNING','WAITING')",
            (session, thread),
        ).fetchone()
        is not None
    )


def enqueue(
    db: sqlite3.Connection,
    session: str,
    thread: str,
    request_id: str,
    text: str,
    now: float,
    *,
    origin: str,
    quoted_context: str = "",
) -> tuple[Turn, bool]:
    """Keep the request and any accompanying quoted material in separate blocks."""
    payload = {"thread": thread, "text": text}
    content = [{"type": "text", "text": text}]
    if quoted_context:
        payload["quoted_context"] = quoted_context
        content.append({"type": "text", "text": quoted_context})
    if previous := signals.previous(db, session, request_id, payload):
        return _get(db, previous), False
    if origin == "owner":
        waiting = db.execute(
            "SELECT * FROM turns WHERE session=? AND thread=? AND status='WAITING'",
            (session, thread),
        ).fetchone()
        if waiting:
            turn = replace(_turn(waiting), updated_at=now)
            signals.accept(db, turn, "steer", request_id, payload)
            return turn, False
    turn_id = uuid4().hex
    db.execute(
        """INSERT INTO turns(id,session,thread,request_id,status,created_at,updated_at)
           VALUES(?,?,?,?,'QUEUED',?,?)""",
        (turn_id, session, thread, request_id, now, now),
    )
    turn = _get(db, turn_id)
    event = _append(db, turn, "turn.queued", {"request_id": request_id})
    signals.accept(db, turn, "submit", request_id, payload, event)
    _append(
        db,
        turn,
        "message.committed",
        {"role": "user", "content": content, "origin": origin},
    )
    return turn, True


class SQLiteStore:
    def __init__(self, directory: Path, clock: Clock) -> None:
        self.directory = directory
        self.clock = clock
        self.owner = uuid4().hex
        self.observers: list[Observer] = []
        self._leases: dict[tuple[str, int], float] = {}
        self._writer = ThreadPoolExecutor(max_workers=1)

    def _open(self) -> sqlite3.Connection:
        self.directory.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(
            self.directory / "dqx.sqlite", isolation_level=None, factory=Connection
        )
        db.observers = self.observers
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_SCHEMA + tools.SCHEMA + interactions.SCHEMA + signals.SCHEMA)
        return db

    async def __aenter__(self) -> Self:
        self._db = await asyncio.get_running_loop().run_in_executor(
            self._writer, self._open
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await asyncio.get_running_loop().run_in_executor(self._writer, self._db.close)
        self._writer.shutdown(wait=False)

    async def transaction[T](
        self, action: Callable[[sqlite3.Connection], T], *, read: bool = False
    ) -> T:
        def execute() -> T:
            with self._db:
                self._db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
                return action(self._db)

        return await asyncio.get_running_loop().run_in_executor(self._writer, execute)

    async def shrink(self) -> None:
        """Rewrite the file without its free pages, which still hold deleted text."""

        def execute() -> None:
            self._db.execute("VACUUM")
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

        await asyncio.get_running_loop().run_in_executor(self._writer, execute)

    async def accept_turn(
        self, session: str, thread: str, request_id: str, text: str
    ) -> tuple[Turn, bool]:
        return await self.transaction(
            lambda db: enqueue(
                db, session, thread, request_id, text, self.clock.now(), origin="owner"
            )
        )

    async def control(
        self, turn_id: str, request_id: str, kind: str, text: str | None
    ) -> dict[str, Any]:
        def accept(db: sqlite3.Connection) -> dict[str, Any]:
            turn = replace(_get(db, turn_id), updated_at=self.clock.now())
            payload = {"turn": turn_id, "kind": kind, "text": text}
            receipt = {
                "session": turn.session,
                "turn": turn_id,
                "kind": kind,
                "request_id": request_id,
            }
            if signals.previous(db, turn.session, request_id, payload):
                return receipt
            if not is_open(turn.status):
                raise TurnClosed
            signals.accept(db, turn, kind, request_id, payload)
            if kind == "cancel" and turn.status != TurnStatus.RUNNING:
                _cancel(db, turn)
            return receipt

        return await self.transaction(accept)

    async def inbox(self, turn: Turn, *, if_empty: Records = ()) -> bool:
        def commit(db: sqlite3.Connection, current: Turn) -> bool:
            if signals.inbox(db, current):
                return True
            for kind, data in if_empty:
                _append(db, current, kind, data)
            return False

        return await self._write(turn, commit)

    async def start_run(self, turn_id: str) -> Turn | None:
        def claim(db: sqlite3.Connection) -> Turn | None:
            now = self.clock.now()
            row = db.execute(
                _READY + " AND id=:id", {"now": now, "id": turn_id}
            ).fetchone()
            if not row:
                return None
            turn = replace(_turn(row), updated_at=now)
            if signals.pending(db, turn, "cancel"):
                _cancel(db, turn)
                return None
            if _runs_since(db, turn_id, "turn.waiting") >= _MAX_RUNS or (
                _runs_since(
                    db, turn_id, "turn.waiting", "message.committed", "tool.result"
                )
                >= _MAX_STALLED
            ):
                self._fail(db, turn, "retry_limit", "Run limit reached")
                return None
            signals.awake(db, turn)
            turn = _change(db, turn, TurnStatus.RUNNING, now)
            # A successful claim starts exactly one run. Its number is the epoch.
            db.execute(
                "UPDATE turns SET lease_owner=?, epoch=runs,lease_expires=? WHERE id=?",
                (self.owner, now + _LEASE, turn.id),
            )
            _append(
                db,
                turn,
                "turn.started",
                {
                    "run": turn.runs,
                    "epoch": turn.runs,
                    "owner": self.owner,
                    "expires": now + _LEASE,
                },
            )
            return turn

        turn = await self.transaction(claim)
        if turn:
            live = {k: v for k, v in self._leases.items() if v > turn.updated_at}
            self._leases = live | {(turn.id, turn.runs): turn.updated_at + _LEASE}
        return turn

    def holds(self, turn: Turn) -> bool:
        return self.clock.now() < self._leases.get((turn.id, turn.runs), 0)

    async def turn_transaction[T](
        self, turn: Turn, action: Callable[[sqlite3.Connection, Turn], T]
    ) -> T:
        """Commit extension state and its events together under the active lease."""
        return await self._write(turn, action)

    async def _write[T](
        self,
        turn: Turn,
        action: Callable[[sqlite3.Connection, Turn], T],
        *,
        allow_inflight: bool = False,
    ) -> T:
        def checked(db: sqlite3.Connection) -> T | Stopped:
            now = self.clock.now()
            row = db.execute(
                """SELECT * FROM turns WHERE id=? AND lease_owner=? AND epoch=?
                                    AND lease_expires>? AND status='RUNNING'""",
                (turn.id, self.owner, turn.runs, now),
            ).fetchone()
            if not row:
                raise Fenced("inactive run")
            current = replace(_turn(row), updated_at=now)
            if signals.pending(db, current, "cancel"):
                if not any(
                    c.state == ToolState.RUNNING
                    for c in tools.outstanding(db, current.id)
                ):
                    _cancel(db, current)
                    return Stopped()
                if not allow_inflight:
                    return Stopped()
            return action(db, current)

        result = await self.transaction(checked)
        if isinstance(result, Stopped):
            raise result
        return result

    async def renew(self, turn: Turn) -> None:
        def extend(db: sqlite3.Connection, current: Turn) -> float:
            expires = current.updated_at + _LEASE
            db.execute(
                "UPDATE turns SET lease_expires=? WHERE id=?", (expires, turn.id)
            )
            _append(
                db, current, "lease.renewed", {"epoch": turn.runs, "expires": expires}
            )
            return expires

        expires = await self._write(turn, extend, allow_inflight=True)
        self._leases[turn.id, turn.runs] = expires

    async def release(self, turn: Turn) -> None:
        def drop(db: sqlite3.Connection, current: Turn) -> None:
            db.execute(
                "UPDATE turns SET lease_owner=NULL,lease_expires=NULL WHERE id=?",
                (turn.id,),
            )
            _append(db, current, "run.interrupted", {"run": turn.runs})

        await self._write(turn, drop, allow_inflight=True)

    async def record(self, turn: Turn, kind: str, data: dict[str, Any]) -> None:
        await self._write(turn, lambda db, current: _append(db, current, kind, data))

    async def park(self, turn: Turn, on: str, deadline: float) -> bool:
        def commit(db: sqlite3.Connection, current: Turn) -> bool:
            if tools.outstanding(db, turn.id):
                raise ValueError("tool calls outstanding")
            if signals.awake(db, current):
                return False
            wait = {
                "kind": "signal",
                "on": on,
                "deadline": deadline,
                "interaction": None,
            }
            _wait(db, current, wait)
            return True

        return await self._write(turn, commit)

    async def wake(self, on: str) -> list[str]:
        def insert(db: sqlite3.Connection) -> list[str]:
            now = self.clock.now()
            # A running turn may have checked just before this and be about to
            # park, in this process or another. Leave it the wake to find.
            turns = db.execute(
                """SELECT * FROM turns WHERE status='RUNNING' OR (status='WAITING'
                AND json_extract(wait,'$.kind')='signal' AND json_extract(wait,'$.on')=?)""",
                (on,),
            ).fetchall()
            for row in turns:
                turn = replace(_turn(row), updated_at=now)
                signals.accept(db, turn, "wake", uuid4().hex, {"on": on})
            return [row["session"] for row in turns]

        return await self.transaction(insert)

    async def commit_reply(
        self, turn: Turn, content: list[Block], calls: Sequence[ToolCall] = ()
    ) -> bool:
        def commit(db: sqlite3.Connection, current: Turn) -> bool:
            if [b["id"] for b in content if b["type"] == "tool_use"] != [
                c.call_id for c in calls
            ]:
                raise ValueError("missing tool intent")
            _append(
                db,
                current,
                "message.committed",
                {"role": "assistant", "content": content, "origin": None},
            )
            for call in calls:
                tools.insert(db, call, current.updated_at)
                _append(db, current, "tool.requested", asdict(call))
            if calls or signals.pending(db, current, "steer"):
                return False
            if tools.outstanding(db, turn.id):
                _wait(db, current, interactions.waiting(db, turn.id))
                return True
            _change(db, current, TurnStatus.SUCCEEDED, current.updated_at)
            _append(db, current, "turn.succeeded", {})
            return True

        return await self._write(turn, commit)

    async def tool_calls(self, turn: Turn) -> list[ToolCall]:
        return await self.transaction(
            lambda db: tools.outstanding(db, turn.id), read=True
        )

    async def respond(
        self, interaction: str, request_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]:
        def accept(db: sqlite3.Connection) -> dict[str, Any]:
            card = interactions.get(db, interaction)
            turn = replace(_get(db, card["turn"]), updated_at=self.clock.now())
            return interactions.respond(db, turn, card, request_id, answer)

        return await self.transaction(accept)

    async def resolve(self, turn: Turn, call: ToolCall) -> bool:
        return await self._write(
            turn, lambda db, current: interactions.resolve(db, current, call)
        )

    async def mark(
        self,
        turn: Turn,
        call: ToolCall,
        state: ToolState,
        result: ToolOutcome | None = None,
        *,
        approval: Approval | None = None,
    ) -> None:
        def commit(db: sqlite3.Connection, current: Turn) -> None:
            if isinstance(result, ToolWrite):
                outcome = (
                    ToolOutcome("Cancelled before local commit", True)
                    if not result.receipt and signals.pending(db, current, "cancel")
                    else result.write(db, current)
                )
                if isinstance(outcome, Deferred):
                    interactions.defer(db, current, call, outcome)
                    return
                target = ToolState.FAILED if outcome.is_error else ToolState.SUCCEEDED
                interactions.mark(db, current, call, target, outcome)
            else:
                interactions.mark(db, current, call, state, result, approval=approval)

        lock = result.lock if isinstance(result, ToolWrite) else None
        async with lock or nullcontext():
            await self._write(
                turn,
                commit,
                allow_inflight=state
                in {ToolState.SUCCEEDED, ToolState.FAILED, ToolState.UNKNOWN},
            )

    async def apply(self, turn: Turn) -> Literal["tool.applied", "turn.waiting"] | None:
        def commit(
            db: sqlite3.Connection, current: Turn
        ) -> Literal["tool.applied", "turn.waiting"] | None:
            if content := tools.results(db, turn.id):
                event = _append(
                    db,
                    current,
                    "message.committed",
                    {"role": "user", "content": content, "origin": None},
                )
                tools.applied(db, turn.id, event)
                return "tool.applied"
            if signals.unanswered(db, current):
                return None
            _wait(db, current, interactions.waiting(db, turn.id))
            return "turn.waiting"

        return await self._write(turn, commit)

    def _fail(
        self, db: sqlite3.Connection, turn: Turn, code: str, message: str
    ) -> None:
        # Exhausting retries is not evidence that an attempted effect failed.
        for call in tools.outstanding(db, turn.id):
            if call.state == ToolState.RUNNING:
                interactions.mark(db, turn, call, ToolState.UNKNOWN)
        if tools.unanswered(db, turn.id):
            _wait(db, turn, interactions.waiting(db, turn.id))
            return
        _close(db, turn)
        error = {"code": code, "message": message}
        db.execute("UPDATE turns SET error=? WHERE id=?", (json.dumps(error), turn.id))
        updated = _change(db, turn, TurnStatus.FAILED, turn.updated_at)
        _append(db, updated, "turn.failed", {"error": updated.error})

    async def fail_turn(self, turn: Turn, code: str, message: str) -> None:
        await self._write(
            turn, lambda db, current: self._fail(db, current, code, message)
        )

    async def open_turns(self) -> list[Turn]:
        return await self.transaction(
            lambda db: [
                _turn(row)
                for row in db.execute(
                    _READY + " ORDER BY rowid", {"now": self.clock.now()}
                )
            ],
            read=True,
        )

    async def turn(self, turn_id: str) -> Turn:
        return await self.transaction(lambda db: _get(db, turn_id), read=True)

    async def events_after(self, session: str, after: int) -> list[Event]:
        return await self.transaction(
            lambda db: _events(db, "session=? AND id>?", session, after), read=True
        )

    async def thread_events(self, session: str, thread: str) -> list[Event]:
        return await self.transaction(
            lambda db: _events(db, "session=? AND thread=?", session, thread), read=True
        )

    async def snapshot(self, session: str) -> Snapshot:
        def read(db: sqlite3.Connection) -> Snapshot:
            events = _events(db, "session=?", session)
            turns = db.execute(
                "SELECT * FROM turns WHERE session=? AND status NOT IN ('SUCCEEDED','CANCELLED') ORDER BY created_at,rowid",
                (session,),
            )
            messages = [
                dict(id=e.id, thread=e.thread, turn=e.turn, at=e.at, **e.data)
                for e in events
                if e.type == "message.committed"
            ]
            return Snapshot(
                events[-1].id if events else 0,
                messages,
                [_turn(row) for row in turns],
                interactions.open_cards(db, session),
                tools.active(db, session),
                interactions.refused(db, session),
            )

        return await self.transaction(read, read=True)
