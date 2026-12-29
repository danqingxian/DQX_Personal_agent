"""Knock on the owner's phone when something waits for them. The knock says nothing else.

A push passes through Google, Apple, Mozilla or Microsoft and is shown on a locked
screen. So it carries no body at all: the page's service worker shows one fixed
line, and what it is about is read after opening DQX. Without a body there is also
nothing to encrypt, and the signed header is all a push service needs.
"""

import asyncio
import base64
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)

from dqx.runtime.events import select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand, ResourceMissing

type Data = dict[str, Any]

SCHEMA = "CREATE TABLE IF NOT EXISTS pushes(id TEXT PRIMARY KEY, sent_at REAL NOT NULL)"

# The address comes from the page, and DQX calls it from inside the owner's network.
_SERVICES = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "push.apple.com",
    "notify.windows.com",
)
# An answer given within this time never needed a phone.
_WAIT = 30
# Older than this it is news from before the phone was added, or before a long stop.
_FRESH = 3600
_RETRY = 60
_KEEP = 7 * 86400
_TTL = 4 * 3600

log = logging.getLogger(__name__)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _key(path: Path) -> ec.EllipticCurvePrivateKey:
    try:
        key = load_pem_private_key(path.read_bytes(), None)
    except FileNotFoundError:
        key = ec.generate_private_key(ec.SECP256R1())
        text = key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        ).decode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    return key


def endpoint(value: object) -> str:
    """A push service's address, and nothing else DQX could be made to call."""
    if not isinstance(value, str) or len(value) > 2000:
        raise InvalidCommand
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise InvalidCommand from None
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or port not in (None, 443)
        or parts.username is not None
        or not any(host == s or host.endswith("." + s) for s in _SERVICES)
    ):
        raise InvalidCommand
    return value


def _origin(value: object) -> str:
    # Apple refuses a signature that names no real contact. The page's own address is one.
    parts = urlsplit(value) if isinstance(value, str) else None
    if not parts or parts.scheme not in ("https", "http") or not parts.hostname:
        raise InvalidCommand
    return f"{parts.scheme}://{parts.netloc}"


def due(db: sqlite3.Connection, now: float) -> list[str]:
    """What the owner has not been knocked for yet: delivered notices, and cards still open."""
    found = [
        f"notice:{row['id']}"
        for row in select(db, "notify.delivered", since=now - _FRESH)
    ]
    answered = {
        json.loads(row["data"])["id"]
        for row in select(db, "interaction.resolved", since=now - _FRESH)
    }
    for row in select(
        db, "interaction.requested", since=now - _FRESH, before=now - _WAIT
    ):
        if (card := json.loads(row["data"])["id"]) not in answered:
            found.append("card:" + card)
    if not found:
        return []
    sent = {
        key
        for (key,) in db.execute(
            "SELECT id FROM pushes WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(found),),
        )
    }
    return [key for key in found if key not in sent]


class Push:
    def __init__(self, store: SQLiteStore, http: httpx.AsyncClient) -> None:
        self.store = store
        self.http = http
        self._private: ec.EllipticCurvePrivateKey | None = None
        self._resting: dict[str, float] = {}
        self._checked = 0.0

    async def setup(self) -> None:
        self._private = await asyncio.to_thread(
            _key, self.store.directory / "push-key.pem"
        )
        await self.store.transaction(lambda db: db.execute(SCHEMA))

    @property
    def public(self) -> str:
        """What the page hands its browser, so only this DQX can push to it."""
        assert self._private
        point = self._private.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        return _b64(point)

    async def subscribe(self, device: str, address: object, page: object) -> None:
        saved = json.dumps({"endpoint": endpoint(address), "contact": _origin(page)})
        await self._save(device, saved)
        self._resting.pop(device, None)

    async def unsubscribe(self, device: str) -> None:
        await self._save(device, None)

    async def _save(self, device: str, value: str | None) -> None:
        def write(db: sqlite3.Connection) -> None:
            if not db.execute(
                "UPDATE devices SET push=? WHERE id=?", (value, device)
            ).rowcount:
                raise ResourceMissing(device)

        await self.store.transaction(write)

    def _signed(self, address: str, contact: str) -> str:
        """RFC 8292: a short statement of who is pushing and to which service."""
        assert self._private
        parts = urlsplit(address)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(self.store.clock.now()) + 12 * 3600,
            "sub": contact,
        }
        body = ".".join(
            _b64(json.dumps(part, separators=(",", ":")).encode())
            for part in ({"typ": "JWT", "alg": "ES256"}, claims)
        )
        r, s = decode_dss_signature(
            self._private.sign(body.encode(), ec.ECDSA(hashes.SHA256()))
        )
        token = body + "." + _b64(r.to_bytes(32) + s.to_bytes(32))
        return f"vapid t={token}, k={self.public}"

    async def knock(self, device: str) -> bool:
        """Push to one device now. False when it did not go out."""
        row = await self.store.transaction(
            lambda db: db.execute(
                "SELECT push FROM devices WHERE id=?", (device,)
            ).fetchone(),
            read=True,
        )
        if not row or not row["push"]:
            return False
        saved = json.loads(row["push"])
        try:
            response = await self.http.post(
                saved["endpoint"],
                headers={
                    "Authorization": self._signed(saved["endpoint"], saved["contact"]),
                    "TTL": str(_TTL),
                    "Urgency": "high",
                    # A phone that was off gets one knock, not one for each notice.
                    "Topic": "dqx",
                },
                timeout=15,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            log.warning("Push: %s", type(exc).__name__)
            return False
        if response.status_code in (404, 410):
            # The browser dropped it. Only the page can subscribe again.
            await self.unsubscribe(device)
            return False
        if not response.is_success:
            log.warning("Push refused: %s", response.status_code)
        return response.is_success

    async def tick(self) -> None:
        """Knock once for everything new. Each device that fails is left alone for a while."""
        now = self.store.clock.now()
        if 0 <= now - self._checked < 5:
            return
        self._checked = now

        def read(db: sqlite3.Connection) -> tuple[list[str], list[str]]:
            listening = [
                row["id"]
                for row in db.execute("SELECT id FROM devices WHERE push IS NOT NULL")
            ]
            return listening, due(db, now) if listening else []

        listening, waiting = await self.store.transaction(read, read=True)
        ready = [d for d in listening if self._resting.get(d, 0) <= now]
        if not waiting or not ready:
            return
        went = await asyncio.gather(*(self.knock(d) for d in ready))
        for device, ok in zip(ready, went, strict=True):
            if not ok:
                self._resting[device] = now + _RETRY
        if not any(went):
            return

        def record(db: sqlite3.Connection) -> None:
            db.executemany(
                "INSERT OR IGNORE INTO pushes VALUES(?,?)", [(k, now) for k in waiting]
            )
            db.execute("DELETE FROM pushes WHERE sent_at<?", (now - _KEEP,))

        # Knocking twice after a crash is harmless: the phone shows one line either way.
        await self.store.transaction(record)
