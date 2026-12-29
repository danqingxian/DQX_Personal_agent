"""The item is the current projection. Its events also hold the recoverable editions."""

import json
import sqlite3
from uuid import uuid4

from dqx.app import items, outbox
from dqx.harness.usage import total
from dqx.runtime.events import emit, payload, select
from dqx.runtime.store import enqueue
from dqx.runtime.types import ResourceMissing

from . import collaboration, page
from .compose import Data, InvalidPage
from .materials import public

NOTES = "CREATE TABLE IF NOT EXISTS page_notes(project TEXT PRIMARY KEY, text TEXT NOT NULL)"
SESSION = "pages"
BUSY = {"queued", "reading", "writing"}
MAX_AUTOMATIC = 6
WINDOW = 86400


def get(db: sqlite3.Connection, key: str) -> Data:
    item = items.get(db, key)
    if item["session"] != SESSION:
        raise ResourceMissing(key)
    return item


def listing(db: sqlite3.Connection) -> list[Data]:
    rows = db.execute(
        "SELECT * FROM items WHERE session=? ORDER BY updated_at DESC, rowid DESC",
        (SESSION,),
    )
    return [items.unpack(row) for row in rows]


def last(db: sqlite3.Connection, item: Data, kind: str) -> Data:
    row = select(
        db, kind, session=SESSION, match=("id", item["id"]), latest=True
    ).fetchone()
    return json.loads(row["data"]) if row else {}


def event(
    db: sqlite3.Connection, project: Data, kind: str, now: float, **data: object
) -> int:
    return emit(
        db, SESSION, project["thread"], kind, {"id": project["id"], **data}, now
    )


def progress(db: sqlite3.Connection, item: Data) -> Data:
    return last(db, item, "page.progress")


def stage(
    db: sqlite3.Connection, item: Data, now: float, status: str, **fields: object
) -> None:
    previous = progress(db, item)
    payload = {
        "turn": "",
        "error": "",
        "checked": previous.get("checked"),
        "due": None,
        **fields,
    }
    event(db, item, "page.progress", now, status=status, **payload)


def interval(sources: list[Data]) -> float:
    remote = [s for s in sources if s["type"] == "url"]
    if not remote:
        return 300.0
    return 180.0 if any(s["kind"] == "weather" for s in remote) else 600.0


def ready(
    db: sqlite3.Connection,
    item: Data,
    now: float,
    *,
    checked: float | None = None,
    error: str = "",
    retry: float | None = None,
) -> None:
    state = item["state"]
    due = None
    if state["watch"]:
        due = (
            retry
            if retry is not None
            else now
            + (
                max(90, interval(state["sources"]))
                if error
                else interval(state["sources"])
            )
        )
    stage(
        db,
        item,
        now,
        "error" if error else "ready",
        error=error,
        due=due,
        checked=checked if checked is not None else progress(db, item).get("checked"),
    )


def readings(db: sqlite3.Connection, item: Data, turn: str) -> tuple[Data, list[Data]]:
    # Publication and all helpers use the same committed receipts. A save
    # intent cannot replace a selected file or URL with a new source.
    rows = select(db, "message.committed", turn=turn, match=("role", "user"))
    first = json.loads(rows.fetchone()["data"])
    task = json.loads(first["content"][0]["text"])
    if task["observed"]:
        return task, json.loads(payload(db, task["observed"]))["sources"]
    by_id = {
        block["tool_use_id"]: block["content"]
        for row in rows
        for block in json.loads(row["data"])["content"]
        if block["type"] == "tool_result" and not block["is_error"]
    }
    sources = item["state"]["sources"]
    if any(s["id"] not in by_id for s in sources):
        raise InvalidPage("还没读完选定的资料。")
    return task, [json.loads(by_id[s["id"]]) for s in sources]


def schedule(
    db: sqlite3.Connection,
    item: Data,
    now: float,
    reason: str,
    observed: int | None = None,
    *,
    message: str = "",
    bot: str = "",
    together: bool = False,
) -> None:
    work = {
        "id": item["id"],
        "reason": reason,
        "observed": observed,
        "message": message,
        "bot": bot,
        "all": together,
    }
    # A replacement is new item work. Owner chat input would steer the
    # waiting delegation that this command is about to cancel.
    turn, _ = enqueue(
        db,
        SESSION,
        item["thread"],
        "page-" + uuid4().hex,
        json.dumps(work),
        now,
        origin="watch" if reason in {"auto", "routine"} else "item",
    )
    if team := item["state"].get("team"):
        if reason == "create":
            message = item["state"]["goal"]
        if message:
            event(
                db,
                item,
                "page.activity",
                now,
                entry=collaboration.entry("question", "你", message, now),
            )
        targets: list[str] = []
        if reason == "create" or together:
            targets = list(team["helpers"])
        if reason == "ask" or team["mode"] == "answer":
            targets.append(bot or team["lead"])
        for key in dict.fromkeys(targets):
            member = collaboration.find(db, key)
            event(
                db,
                item,
                "page.activity",
                now,
                entry=collaboration.entry(
                    "assignment", collaboration.label(member), "核对这次的资料。", now
                )
                | {
                    "bot": key,
                    "role": "helper"
                    if key in team["helpers"] and (reason == "create" or together)
                    else "lead",
                },
            )
    stage(db, item, now, "queued", turn=turn.id, reason=reason)


def save(
    db: sqlite3.Connection,
    item: Data,
    now: float,
    *,
    changes: list[Data] | None = None,
    headline: str = "",
) -> Data:
    state = item["state"]
    if changes is not None:
        state.update(edition=state["edition"] + 1, changes=changes, headline=headline)
    title = state.get("page", {}).get("title", item["title"])
    updated = items.change(
        db,
        item,
        "edit",
        {"state": state, "title": title, "expected_revision": item["revision"]},
        now,
    )
    emit(db, SESSION, item["thread"], "item.updated", updated, now)
    return updated


def notify(db: sqlite3.Connection, item: Data, now: float, identity: str) -> None:
    # Never put the project name, source, a private annotation or generated
    # language on a surface visible before the owner returns to DQX.
    payload = event(
        db,
        item,
        "page.notice",
        now,
        edition=item["state"]["edition"],
        item=item["id"],
        title="页面有更新",
        summary="打开 DQX 查看变化。",
        source="page",
    )
    outbox.queue(db, SESSION, identity, "web", payload, now)


def automatic(db: sqlite3.Connection, item: Data, now: float) -> list[float]:
    return [
        row["at"]
        for row in select(
            db,
            "page.automatic",
            session=SESSION,
            match=("id", item["id"]),
            since=now - WINDOW,
        )
    ]


def _observations(db: sqlite3.Connection, item: Data) -> Data:
    state = item["state"]
    if "rule" not in state:
        return {}
    rows = select(
        db, "page.reading", session=SESSION, match=("id", item["id"]), recent=48
    )
    return {
        "observer": {
            "rule": {k: v for k, v in state["rule"].items() if k != "shape"},
            "readings": [json.loads(row["data"])["reading"] for row in rows],
        },
        "title": state["goal"],
        "summary": state["headline"],
    }


def project(db: sqlite3.Connection, item: Data, now: float) -> Data:
    state = item["state"]
    phase = progress(db, item)
    aside = last(db, item, "page.aside")
    note = aside.get("text", "")
    if aside and "text" not in aside:
        note = db.execute(
            "SELECT text FROM page_notes WHERE project=?", (item["id"],)
        ).fetchone()[0]
    seen = last(db, item, "page.seen").get("edition", 0)
    actual = last(db, item, "page.notice").get("edition", 0)
    usage = total(
        json.loads(row["data"])
        for row in select(
            db, "model.called", session=SESSION, match=("page", item["id"])
        )
    )
    return {
        **page.view(state),
        **{
            k: state[k]
            for k in (
                "goal",
                "watch",
                "archived",
                "edition",
                "headline",
                "changes",
                "requests",
            )
        },
        **({"recipe": state["recipe"]} if "recipe" in state else {}),
        **_observations(db, item),
        **collaboration.projection(db, item),
        "id": item["id"],
        "revision": item["revision"],
        "created": item["created_at"],
        "updated": item["updated_at"],
        "aside": note,
        "asideVersion": aside.get("version", 0),
        "sources": [public(source) for source in state["sources"]],
        "status": phase.get("status", "ready"),
        "error": phase.get("error", ""),
        "checked": phase.get("checked"),
        "due": phase.get("due"),
        "unread": actual > seen,
        "automatic": len(automatic(db, item, now)),
        "usage": {
            "calls": usage["calls"],
            "input": usage["input_tokens"],
            "output": usage["output_tokens"],
        },
        "cost": round(usage["cost_usd"], 7) if usage["calls"] else None,
    }


def editions(
    db: sqlite3.Connection, key: str, *, revision: int | None = None
) -> list[Data]:
    get(db, key)
    records = []
    edition = 0
    for row in select(db, "item.updated", session=SESSION, match=("id", key)):
        saved = json.loads(row["data"])
        state = saved["state"]
        if revision is not None:
            if saved["revision"] == revision and state.get("page"):
                return [state]
            continue
        if state["edition"] > edition:
            edition = state["edition"]
            records.append(
                {
                    "edition": edition,
                    "revision": saved["revision"],
                    "at": row["at"],
                    "headline": state["headline"],
                    "changes": state["changes"],
                    **page.view(state),
                }
            )
    return list(reversed(records[-40:]))
