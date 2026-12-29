"""Relay registrations. Pairing and revocation remain exclusively with DQX."""

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import TypedDict

from .keys import b64u, device_id, unb64u, write_private


class LinkError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Registration(TypedDict):
    role: str
    identityKey: str
    tokenHash: str
    firstSeen: int
    lastSeen: int


def _read(path: Path) -> dict[str, Registration]:
    try:
        records = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(records, dict):
        raise TypeError("Invalid relay registry")
    for name, row in records.items():
        if not (
            isinstance(row, dict)
            and row.get("role") in ("host", "client")
            and isinstance(row.get("identityKey"), str)
            and device_id(unb64u(row["identityKey"])) == name
            and isinstance(row.get("tokenHash"), str)
            and len(unb64u(row["tokenHash"])) == 32
            and type(row.get("firstSeen")) is int
            and type(row.get("lastSeen")) is int
        ):
            raise ValueError("Invalid relay registration")
    return records


class Registry:
    """The first hello pins a role, public key and token hash before acknowledgement."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._records: dict[str, Registration] = {}
        self._lock = asyncio.Lock()
        self._window = time.monotonic()
        self._added = 0

    async def load(self) -> None:
        if self.path is not None:
            self._records = await asyncio.to_thread(_read, self.path)

    async def admit(self, name: str, role: str, key: str, token: str) -> None:
        digest = b64u(hashlib.sha256(token.encode()).digest())
        async with self._lock:
            known = self._records.get(name)
            if known is not None:
                if (
                    known["role"] != role
                    or known["identityKey"] != key
                    or not hmac.compare_digest(known["tokenHash"], digest)
                ):
                    raise LinkError("AUTH_INVALID")
            else:
                if len(self._records) >= 100_000:
                    raise LinkError("SERVER_FULL")
                now = time.monotonic()
                if now - self._window >= 3600:
                    self._window, self._added = now, 0
                if self._added >= 20:
                    raise LinkError("RATE_LIMITED")
                self._added += 1

            seen = time.time_ns() // 1_000_000
            record = Registration(
                role=role,
                identityKey=key,
                tokenHash=digest,
                firstSeen=known["firstSeen"] if known else seen,
                lastSeen=seen,
            )
            if self.path is not None:
                # Publish in memory only when the on-disk replacement succeeds.
                await asyncio.to_thread(
                    write_private, self.path, self._records | {name: record}
                )
            self._records[name] = record
