"""The owner's own limits on notices: quiet hours, a daily cap and a head start."""

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from dqx.harness.notify import Rules, leaning
from dqx.runtime.events import select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand

from .commands import command, emit
from .feedback import reactions

_RANGES = {
    "quiet_start": (0, 23),
    "quiet_end": (0, 23),
    "limit": (0, 50),
    "lead": (0, 720),
}


def current(db: sqlite3.Connection) -> Rules:
    row = select(db, "notify.rules", latest=True).fetchone()
    return Rules(**json.loads(row["data"])) if row else Rules()


def described(rules: Rules) -> str:
    quiet = (
        "no quiet hours"
        if rules.quiet_start == rules.quiet_end
        else f"quiet from {rules.quiet_start}:00 to {rules.quiet_end:02d}:00"
    )
    return f"{quiet}, at most {rules.limit} notices a day"


def sources(db: sqlite3.Connection, session: str, now: float) -> list[dict[str, Any]]:
    """What the owner's recent answers did to each source they answered about."""
    titles = {}
    for row in select(db, "notify.delivered", session=session):
        data = json.loads(row["data"])
        titles[data["source"]] = data["title"] or data["summary"][:40]
    out = []
    for source, title in titles.items():
        said = reactions(db, session, source, now)
        lean = "drop" if "never" in said else leaning(said)
        if lean:
            out.append({"source": source, "title": title, "effect": lean})
    return out


async def change(
    store: SQLiteStore, request: str, patch: dict[str, Any]
) -> dict[str, Any]:
    if not patch or any(
        name not in _RANGES
        or type(value) is not int
        or not _RANGES[name][0] <= value <= _RANGES[name][1]
        for name, value in patch.items()
    ):
        raise InvalidCommand

    def write(db: sqlite3.Connection) -> dict[str, Any]:
        now = store.clock.now()

        def apply() -> int:
            data = asdict(current(db)) | patch
            return emit(db, "main", "main", "notify.rules", data, now)

        return command(db, "main", request, {"notify_rules": patch}, now, apply)

    return await store.transaction(write)
