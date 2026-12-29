"""One credential for each of the owner's other devices, so one can be taken back alone.

The access token made at the first start opens everything and cannot be replaced
without signing in again everywhere. A phone gets its own instead: it shows a
code that is good once and for ten minutes, and receives a token that only its
own row in the list accepts. Only digests are kept here.
"""

import hashlib
import secrets
import sqlite3
from typing import Any
from uuid import uuid4

from dqx.link.pairing import PairingCode
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand, ResourceMissing

from .commands import emit

type Data = dict[str, Any]

SCHEMA = """CREATE TABLE IF NOT EXISTS devices(
id TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
created_at REAL NOT NULL, seen_at REAL NOT NULL, push TEXT)"""

SESSION = "_devices"
_LIMIT = 20
_NAME = 40
# Often enough to tell which phone is still used, without a write for each request.
_SEEN_EVERY = 300


class NotAllowed(Exception):
    """Only the owner's own access token may do this."""


class Devices:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self._code = PairingCode(store.clock.now)
        # Checked on every request, so it is kept in memory. This process is the only writer.
        self._known: dict[str, str] = {}
        self._seen: dict[str, float] = {}

    async def setup(self) -> None:
        def read(db: sqlite3.Connection) -> list[sqlite3.Row]:
            db.execute(SCHEMA)
            return db.execute("SELECT * FROM devices").fetchall()

        for row in await self.store.transaction(read):
            self._known[row["digest"]] = row["id"]
            self._seen[row["id"]] = row["seen_at"]

    def who(self, digest: str) -> str | None:
        return self._known.get(digest)

    def active(self, device: str) -> bool:
        return device in self._seen

    def offer(self) -> Data:
        code, expires_at = self._code.open()
        return {"code": code, "expires_at": expires_at}

    async def claim(self, code: object, name: object) -> Data:
        """Exchange the open code for a new credential. Its token is said once, here."""
        if (
            not isinstance(code, str)
            or not isinstance(name, str)
            or not name.strip()
            or len(name) > _NAME
        ):
            raise InvalidCommand
        if not self._code.take(code):
            raise ResourceMissing("code")
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = self.store.clock.now()
        device = {"id": uuid4().hex, "name": name.strip(), "created_at": now}

        def add(db: sqlite3.Connection) -> None:
            if db.execute("SELECT count(*) FROM devices").fetchone()[0] >= _LIMIT:
                raise InvalidCommand
            db.execute(
                "INSERT INTO devices VALUES(?,?,?,?,?,NULL)",
                (device["id"], device["name"], digest, now, now),
            )
            emit(db, SESSION, "main", "device.added", device, now)

        await self.store.transaction(add)
        self._known[digest] = str(device["id"])
        self._seen[str(device["id"])] = now
        return {"token": token, "device": device}

    async def listing(self, current: str | None) -> list[Data]:
        rows = await self.store.transaction(
            lambda db: db.execute("SELECT * FROM devices ORDER BY rowid").fetchall(),
            read=True,
        )
        return [
            {k: row[k] for k in ("id", "name", "created_at")}
            | {
                "seen_at": self._seen[row["id"]],
                "push": row["push"] is not None,
                "current": row["id"] == current,
            }
            for row in rows
        ]

    async def revoke(self, device: str) -> None:
        now = self.store.clock.now()

        def drop(db: sqlite3.Connection) -> str:
            row = db.execute(
                "DELETE FROM devices WHERE id=? RETURNING digest,name", (device,)
            ).fetchone()
            if not row:
                raise ResourceMissing(device)
            emit(
                db,
                SESSION,
                "main",
                "device.revoked",
                {"id": device, "name": row["name"]},
                now,
            )
            return row["digest"]

        digest = await self.store.transaction(drop)
        self._known.pop(digest, None)
        self._seen.pop(device, None)

    async def saw(self, device: str) -> None:
        now = self.store.clock.now()
        if now - self._seen.get(device, now) < _SEEN_EVERY:
            return
        self._seen[device] = now
        await self.store.transaction(
            lambda db: db.execute(
                "UPDATE devices SET seen_at=? WHERE id=?", (now, device)
            )
        )
