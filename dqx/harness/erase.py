"""Erase a memory with the conversation it came from, and check that it is gone.

Forgetting (memory.forget) only stops a memory from being used. This is the owner's
separate, final choice: it is offered in settings, never to a model.
"""

import asyncio
import json
import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Any

from dqx.runtime import erase, signals
from dqx.runtime.events import emit, select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand, ResourceMissing

from .memory import entry

type Data = dict[str, Any]
_READS = ("context.recalled", "memory.recalled")
_LARGEST = 4 * 1024 * 1024


def _versions(db: sqlite3.Connection, bot: str, key: str) -> list[Data]:
    """The memory with everything it replaced and was replaced by."""
    rows = db.execute(
        """WITH RECURSIVE family(id) AS (
            SELECT id FROM memories WHERE id=? AND bot=?
            UNION
            SELECT m.id FROM family f JOIN memories mine ON mine.id=f.id
            JOIN memories m ON m.bot=mine.bot AND
                (m.id IN (mine.supersedes,mine.replaced_by)
                 OR m.supersedes=mine.id OR m.replaced_by=mine.id)
        ) SELECT m.* FROM memories m JOIN family USING(id) ORDER BY m.rowid""",
        (key, bot),
    ).fetchall()
    if not rows:
        raise ResourceMissing(key)
    return [entry(row) for row in rows]


def _said_in(db: sqlite3.Connection, versions: list[Data]) -> set[str]:
    """The turns the owner said it in: where it was saved, or the messages it cites."""
    ids = {row["id"] for row in versions}
    turns = erase.turns_of(
        db, {k for row in versions for k in row["source"].get("ids", ())}
    )
    cited = {row["id"] for row in versions if row["source"].get("ids")}
    for event in select(db, "memory.changed"):
        data = json.loads(event["data"])
        # A compaction or the nightly review also writes this event, in a turn that
        # is not where the owner said it.
        if (
            event["turn"]
            and data["id"] in ids - cited
            and data["status"] == "active"
            and event["session"] != "_maintenance"
        ):
            turns.add(event["turn"])
    return turns


def _read_in(db: sqlite3.Connection, versions: list[Data]) -> set[str]:
    ids = {row["id"] for row in versions}
    return {
        event["turn"]
        for event in select(db, *_READS)
        if event["turn"] and ids.intersection(json.loads(event["data"]).get("ids", ()))
    }


def _files(root: Path, phrases: list[str]) -> list[str]:
    """Files in the workspace that still hold the text. They are the owner's to remove."""
    words = [word.encode() for word in erase.variants(phrases)]
    found = []
    for path in sorted(root.rglob("*")) if root.is_dir() else ():
        with suppress(OSError):
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size > _LARGEST
            ):
                continue
            data = path.read_bytes()
            if any(word in data for word in words):
                found.append(path.relative_to(root).as_posix())
    return found


async def preview(store: SQLiteStore, bot: str, key: str) -> Data:
    """What erasing would remove, and where a rewording of it may remain."""

    def read(db: sqlite3.Connection) -> tuple[Data, list[str]]:
        versions = _versions(db, bot, key)
        said = _said_in(db, versions)
        phrases = list(dict.fromkeys(row["text"] for row in versions))
        return {
            "memories": phrases,
            "messages": erase.conversation(db, said),
            "mentions": [
                row
                for row in erase.conversation(db, _read_in(db, versions) - said)
                if row["role"] == "assistant"
            ],
        }, phrases

    found, phrases = await store.transaction(read, read=True)
    files = await asyncio.to_thread(_files, store.directory / "workspace", phrases)
    return found | {"files": [f for f in files if not f.startswith("outputs/")]}


async def run(
    store: SQLiteStore, bot: str, key: str, request: str, also: list[str]
) -> Data:
    """Erase it, then look for it again. `also` are further turns the owner picked."""
    if not all(isinstance(turn, str) for turn in also):
        raise InvalidCommand
    phrases: list[str] = []

    def change(db: sqlite3.Connection) -> Data:
        now = store.clock.now()

        def write() -> int:
            versions = _versions(db, bot, key)
            ids = {row["id"] for row in versions}
            turns = _said_in(db, versions) | (set(also) & _read_in(db, versions))
            phrases.extend(dict.fromkeys(row["text"] for row in versions))
            count = erase.erase(
                db,
                phrases,
                turns,
                lambda data: bool(ids.intersection(data.get("memory_ids", ()))),
            )
            for row in db.execute(
                """SELECT rowid,id,text FROM memories
                WHERE id IN (SELECT value FROM json_each(?))""",
                (json.dumps(sorted(ids)),),
            ).fetchall():
                # The index holds its own copy of the words.
                db.execute(
                    "INSERT INTO memories_fts(memories_fts,rowid,text) VALUES('delete',?,?)",
                    (row["rowid"], row["text"]),
                )
                db.execute("DELETE FROM memories WHERE id=?", (row["id"],))
            db.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
            receipt = {
                "ids": sorted(ids),
                "turns": sorted(turns),
                "records": count,
                "tables": erase.leftovers(db, phrases),
            }
            return emit(db, "main", "main", "memory.erased", receipt, now)

        return signals.command(
            db,
            "main",
            request,
            {"erase": key, "bot": bot, "also": sorted(also)},
            now,
            write,
        )

    receipt = await store.transaction(change)
    # Everything below may run again after a crash: a retry gets the same receipt.
    outputs = await store.transaction(
        lambda db: erase.executions(db, receipt["turns"]), read=True
    )

    def clean() -> list[str]:
        root = store.directory / "workspace"
        for execution in outputs:
            (root / "outputs" / f"{execution}.txt").unlink(missing_ok=True)
        return _files(root, phrases) if phrases else []

    files = await asyncio.to_thread(clean)
    await store.shrink()
    return {
        "memories": len(receipt["ids"]),
        "records": receipt["records"],
        # Places the text can still be read. DQX's own tables outside the
        # conversation (an item, a reminder) and the owner's files are left alone.
        "left": {"tables": receipt["tables"], "files": files},
    }
