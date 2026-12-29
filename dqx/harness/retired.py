"""Present previous retrievals for a new decision without rewriting evidence."""

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import replace
from pathlib import PurePath

from dqx.runtime.events import select
from dqx.runtime.types import Event

from .memory import Memory

_REMOVED = "[Historical retrieval unavailable. Consult current memories.]"
_READS = {"context.recalled", "memory.recalled"}


def wording(text: str) -> str:
    """Ignore routine formatting of a complete fact, not words inside it."""
    return " ".join(text.casefold().split()).rstrip(".。").rstrip()


def memory_changes(db: sqlite3.Connection, bot: str, after: int) -> dict[str, int]:
    """Check changes since the oldest citation, including other sessions."""
    changes: dict[str, int] = {}
    for row in select(db, "memory.changed", after_id=after):
        data = json.loads(row["data"])
        if data["bot"] in {bot, "shared"}:
            changes[wording(data["text"])] = row["id"]
    return changes


def retrieval_ids(events: list[Event], through: int) -> list[str]:
    # Keep the dependency even if a summary was generated while the owner
    # was editing a record. A commit timestamp cannot establish what it saw.
    return sorted(
        {
            key
            for e in events
            if e.id <= through and e.type in _READS
            for key in e.data.get("ids", ())
        }
    )


def retrieval_calls(events: list[Event]) -> dict[str, str]:
    """Map executions to the originating recall, including old file previews."""
    calls: dict[str, str] = {}
    previews: dict[PurePath, str] = {}
    for e in events:
        if e.type != "tool.requested":
            continue
        data = e.data
        key = data["execution_id"]
        if data["name"] == "recall":
            calls[key] = key
            previews[PurePath("outputs", f"{key}.txt")] = key
        elif data["name"] == "read_file":
            path = data["arguments"].get("path")
            if isinstance(path, str) and (source := previews.get(PurePath(path))):
                calls[key] = source
    return calls


async def forgotten(memory: Memory, ids: Iterable[int]) -> set[int]:
    """Owner messages a deleted memory came from. A checkpoint stops quoting them."""
    wanted = sorted(set(ids))
    if not wanted:
        return set()

    def read(db: sqlite3.Connection) -> set[int]:
        rows = db.execute(
            """SELECT DISTINCT cited.value FROM memories, json_each(memories.source, '$.ids') cited
               WHERE memories.bot IN (?, 'shared') AND memories.status='deleted'
               AND cited.value IN (SELECT value FROM json_each(?))""",
            (memory.bot, json.dumps(wanted)),
        )
        return {key for (key,) in rows}

    return await memory.store.transaction(read, read=True)


async def current_reads(memory: Memory, events: list[Event], turn: str) -> list[Event]:
    # A resumed turn keeps its own already committed snapshots.
    earlier = [e for e in events if e.turn != turn]
    snapshots = [e for e in earlier if e.type in _READS]
    calls = retrieval_calls(earlier)
    if not snapshots and not calls:
        return events
    ids = {key for e in snapshots for key in e.data.get("ids", ())}

    def inactive(db: sqlite3.Connection) -> set[str]:
        live = db.execute(
            """SELECT id FROM memories WHERE status='active'
               AND (until IS NULL OR until>?)
               AND id IN (SELECT value FROM json_each(?))""",
            (memory.store.clock.now(), json.dumps(sorted(ids))),
        )
        return ids.difference(key for (key,) in live)

    retired = await memory.store.transaction(inactive, read=True) if ids else set()
    tracked = {
        e.data["execution_id"]
        for e in snapshots
        if e.type == "memory.recalled" and "ids" in e.data
    }
    removed = {e.id for e in snapshots if retired.intersection(e.data.get("ids", ()))}
    # A successful pre-upgrade recall without record ids cannot be verified.
    unavailable = set(calls.values()) - tracked
    unavailable.update(
        e.data["execution_id"]
        for e in snapshots
        if e.id in removed and e.type == "memory.recalled"
    )
    if not removed and not unavailable:
        return events
    executions = {key for key, origin in calls.items() if origin in unavailable}
    pairs = {
        (e.turn, e.data["call_id"])
        for e in earlier
        if e.type == "tool.requested" and e.data["execution_id"] in executions
    }
    removed.update(
        e.id
        for e in earlier
        if e.type == "tool.result"
        and e.data["execution_id"] in executions
        and e.data["state"] == "SUCCEEDED"
    )
    first = min(removed, default=None)

    def project(e: Event) -> Event:
        data = e.data
        if e.type in _READS and e.id in removed:
            masked = {"text": _REMOVED} if e.type == "context.recalled" else {}
            return replace(e, data=data | masked | {"ids": []})
        if e.type == "context.compacted":
            if "memory_ids" in data:
                stale = bool(retired.intersection(data["memory_ids"]))
            else:
                stale = first is not None and first <= data["through"]
            if stale:
                masked = {"summary": _REMOVED, "state": None, "memory_ids": []}
                return replace(e, data=data | masked)
        if e.type == "tool.result" and e.id in removed:
            return replace(
                e, data=data | {"result": data["result"] | {"content": _REMOVED}}
            )
        if pairs and e.type == "message.committed" and data["role"] == "user":
            blocks = [
                b | {"content": _REMOVED}
                if b["type"] == "tool_result" and (e.turn, b["tool_use_id"]) in pairs
                else b
                for b in data["content"]
            ]
            return replace(e, data=data | {"content": blocks})
        return e

    return [project(e) for e in events]
