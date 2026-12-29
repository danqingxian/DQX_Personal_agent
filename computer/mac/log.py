"""The Mac's own record of the work DQX asked for, one row per work id, and which Codex
session continues which DQX thread.

A repeated ask with the same id is answered from this row instead of doing the work again,
and the owner can read what this Mac did without trusting DQX's logs. What DQX sent is
never stored here; a row keeps only a short description of it.
"""

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The work state table: a state and the states it may move to. Work starts `running`.
# `lost` means the program ended under it, so nobody knows how far it got; the program
# moves a lost row back to `running` only for work that is safe to do twice.
MOVES: dict[str, frozenset[str]] = {
    "running": frozenset({"done", "stopped", "lost"}),
    "lost": frozenset({"running"}),
    "done": frozenset(),
    "stopped": frozenset(),
}
_ENDED = frozenset({"done", "stopped", "lost"})
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS work(
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, digest TEXT NOT NULL, what TEXT NOT NULL,
    state TEXT NOT NULL, result TEXT, started_at REAL NOT NULL, ended_at REAL)""",
    # DQX's thread key to the Codex (ACP) session that continues it.
    "CREATE TABLE IF NOT EXISTS codex_threads(key TEXT PRIMARY KEY, session TEXT NOT NULL)",
)


class IllegalMove(Exception):
    """A move the state table does not allow."""


@dataclass(frozen=True)
class Work:
    id: str
    kind: str
    digest: str
    what: str
    state: str
    result: dict[str, Any] | None
    started_at: float
    ended_at: float | None


class Log:
    """The work log in one SQLite file. Every statement runs on one thread, in order, so
    the event loop never blocks on the disk and two asks never interleave a check and a
    write."""

    def __init__(self, path: Path, now: Callable[[], float]) -> None:
        """`now` gives wall-clock seconds for the row times the owner reads."""
        self._path = path
        self._now = now
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mac-log")
        self._db: sqlite3.Connection | None = None

    async def open(self) -> list[str]:
        """Open the file and mark every row still `running` as `lost`: the program that ran
        it has ended. Returns the ids it marked."""

        def open_() -> list[str]:
            # Only the owner may read what this Mac did; sqlite would create it 0644.
            os.close(os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600))
            db = sqlite3.connect(self._path)
            for statement in _SCHEMA:
                db.execute(statement)
            with db:
                lost = [
                    row[0]
                    for row in db.execute(
                        "UPDATE work SET state='lost', ended_at=? WHERE state='running'"
                        " RETURNING id",
                        (self._now(),),
                    )
                ]
            self._db = db
            return lost

        return await asyncio.get_running_loop().run_in_executor(self._thread, open_)

    async def close(self) -> None:
        await self._run(self._close)
        self._thread.shutdown()

    async def get(self, id: str) -> Work | None:
        return await self._run(lambda db: _row(db, id))

    async def stop_if_missing(self, id: str) -> None:
        """A stop can overtake a dispatched start. Reserve its id even after restart."""

        def record(db: sqlite3.Connection) -> None:
            now = self._now()
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO work(id, kind, digest, what, state, started_at, ended_at)"
                    " VALUES(?,'cancel','','开始前取消','stopped',?,?)",
                    (id, now, now),
                )

        await self._run(record)

    async def add(
        self, id: str, kind: str, digest: str, what: str
    ) -> tuple[Work, bool]:
        """The row for `id`, and whether this call created it as `running`; the row that
        was already there wins."""

        def add(db: sqlite3.Connection) -> tuple[Work, bool]:
            with db:
                created = db.execute(
                    "INSERT OR IGNORE INTO work(id, kind, digest, what, state, started_at)"
                    " VALUES(?,?,?,?,'running',?)",
                    (id, kind, digest, what[:200], self._now()),
                ).rowcount
            work = _row(db, id)
            assert work is not None
            return work, created == 1

        return await self._run(add)

    async def move(
        self, id: str, to: str, result: dict[str, Any] | None = None
    ) -> Work:
        """Move a row along the state table; raises IllegalMove if the table forbids it.
        Only `done` keeps a result."""

        def move(db: sqlite3.Connection) -> Work:
            work = _row(db, id)
            if work is None or to not in MOVES[work.state]:
                raise IllegalMove(f"{id} cannot go from {work and work.state} to {to}")
            now = self._now()
            with db:
                db.execute(
                    "UPDATE work SET state=?, result=?, started_at=?, ended_at=? WHERE id=?",
                    (
                        to,
                        json.dumps(result, ensure_ascii=False)
                        if to == "done"
                        else None,
                        now if to == "running" else work.started_at,
                        now if to in _ENDED else None,
                        id,
                    ),
                )
            moved = _row(db, id)
            assert moved is not None
            return moved

        return await self._run(move)

    async def session(self, key: str) -> str | None:
        """The Codex session that continues DQX's thread `key`, if one was opened."""

        def find(db: sqlite3.Connection) -> str | None:
            row = db.execute(
                "SELECT session FROM codex_threads WHERE key=?", (key,)
            ).fetchone()
            return row[0] if row else None

        return await self._run(find)

    async def keep_session(self, key: str, session: str | None) -> None:
        """Remember `session` for `key`; None forgets it, so the next step opens a new one."""

        def keep(db: sqlite3.Connection) -> None:
            with db:
                if session is None:
                    db.execute("DELETE FROM codex_threads WHERE key=?", (key,))
                else:
                    db.execute(
                        "INSERT OR REPLACE INTO codex_threads(key, session) VALUES(?,?)",
                        (key, session),
                    )

        await self._run(keep)

    async def _run[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        def call() -> T:
            if self._db is None:
                raise RuntimeError("The work log is not open")
            return work(self._db)

        return await asyncio.get_running_loop().run_in_executor(self._thread, call)

    def _close(self, db: sqlite3.Connection) -> None:
        db.close()
        self._db = None


def _row(db: sqlite3.Connection, id: str) -> Work | None:
    row = db.execute(
        "SELECT id, kind, digest, what, state, result, started_at, ended_at"
        " FROM work WHERE id=?",
        (id,),
    ).fetchone()
    if row is None:
        return None
    id, kind, digest, what, state, result, started_at, ended_at = row
    result = json.loads(result) if result else None
    return Work(id, kind, digest, what, state, result, started_at, ended_at)
