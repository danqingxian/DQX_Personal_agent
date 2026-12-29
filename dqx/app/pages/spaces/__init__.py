"""Independent local installations of three pinned, reviewed Go Bot Spaces."""

import gzip
import json
import secrets
import sqlite3
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from starlette.responses import HTMLResponse

from dqx.app.sources import Snapshot, SourceError

from .summary import project, summary

type Data = dict[str, Any]

SCHEMA = """CREATE TABLE IF NOT EXISTS space_instances(
id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
version INTEGER NOT NULL, value TEXT NOT NULL, updated REAL NOT NULL)"""

_APPS = {
    "money-desk": ("记账工作台", "记下收支，按月份和类别看钱花在哪里。"),
    "habit-tracker": ("习惯打卡", "选好一周里的几天，打卡、补签，看连续天数。"),
    "travel-journal": ("旅行手帐", "排每日行程，勾行李清单，写下旅途见闻。"),
}


class Conflict(Exception):
    """Another writer saved a newer revision. Never retry a stale replacement."""


def catalog() -> list[dict[str, str]]:
    return [
        {"id": key, "title": title, "summary": copy}
        for key, (title, copy) in _APPS.items()
    ]


def _title(kind: str) -> str:
    if not isinstance(kind, str) or kind not in _APPS:
        raise SourceError("没有这款应用。")
    return _APPS[kind][0]


def instances(db: sqlite3.Connection) -> list[Data]:
    rows = db.execute(
        "SELECT id,kind,title,version,updated FROM space_instances ORDER BY updated DESC,id"
    )
    return [
        {
            "id": key,
            "kind": kind,
            "title": title,
            "version": version,
            "updated": updated,
        }
        for key, kind, title, version, updated in rows
    ]


def create(db: sqlite3.Connection, kind: str, title: str, now: float) -> Data:
    default = _title(kind)
    if not isinstance(title, str) or len(title.strip()) > 60 or "\0" in title:
        raise SourceError("请给应用取一个不超过 60 字的名字。")
    title = title.strip() or default
    key = uuid4().hex
    db.execute(
        "INSERT INTO space_instances(id,kind,title,version,value,updated) VALUES(?,?,?,0,'{}',?)",
        (key, kind, title, now),
    )
    return {"id": key, "kind": kind, "title": title, "version": 0, "updated": now}


def _row(db: sqlite3.Connection, key: str) -> tuple[str, str, int, str]:
    row = db.execute(
        "SELECT kind,title,version,value FROM space_instances WHERE id=?", (key,)
    ).fetchone()
    if not row:
        raise SourceError("找不到这份应用记录，请重新选择。")
    return row[0], row[1], row[2], row[3]


def load(db: sqlite3.Connection, id: str) -> Data:
    _, _, version, raw = _row(db, id)
    return {"version": version, "value": json.loads(raw)}


def update(kind: str, current: Data, version: int, value: Data) -> Data:
    _title(kind)
    if type(version) is not int or version != current["version"]:
        raise Conflict("另一页已更新。请先复制本页的改动，再重新打开应用。")
    if not isinstance(value, dict) or set(value) != {kind}:
        raise SourceError("这份记录与应用不匹配。")
    project(kind, value)
    return {"version": version + 1, "value": value}


def save(
    db: sqlite3.Connection, id: str, version: int, value: Data, now: float
) -> Data:
    """Call inside SQLiteStore.transaction. Each whole-document save is conditional."""
    kind, _, current, _ = _row(db, id)
    result = update(kind, {"version": current}, version, value)
    try:
        raw = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        length = len(raw.encode())
    except (TypeError, ValueError, RecursionError):
        raise SourceError("这份记录有损坏的字段，请重新打开应用。") from None
    limit = 8 if kind == "travel-journal" else 2
    if length > limit * 1024 * 1024:
        raise SourceError(f"这份记录超过 {limit} MiB。请精简内容后再保存。")
    edited = db.execute(
        "UPDATE space_instances SET value=?,version=version+1,updated=? WHERE id=? AND version=?",
        (raw, now, id, version),
    )
    if not edited.rowcount:
        raise Conflict("另一页已更新，请重新打开应用。")
    return result


def view(db: sqlite3.Connection, id: str) -> Data:
    """Read the original app revision as a list of individually selectable rows."""
    kind, title, version, raw = _row(db, id)
    report = project(kind, json.loads(raw))
    return {
        "id": id,
        "kind": kind,
        "title": title,
        "version": version,
        "summary": report.summary,
        "rows": report.rows,
    }


def snapshot(db: sqlite3.Connection, id: str, row_id: str = "") -> Snapshot:
    """Read an owner's selected instance as a text-only material."""
    kind, title, _, raw = _row(db, id)
    return summary(kind, json.loads(raw), title=title, row_id=row_id)


def destinations(db: sqlite3.Connection, id: str) -> Data:
    """Let the owner choose a specific trip day or this instance's habit list."""
    kind, title, version, raw = _row(db, id)
    targets = []
    if kind == "travel-journal":
        targets = [
            {
                "id": row["id"],
                "title": row["title"],
                "hint": "添加到这一天的行程，不自动填写时间。",
            }
            for row in project(kind, json.loads(raw)).rows
        ]
    elif kind == "habit-tracker":
        targets.append(
            {
                "id": id,
                "title": title,
                "hint": "标题和正文合为一行习惯名，最多 70 字。从今天起每天打卡，不设提醒。",
            }
        )
    return {"version": version, "targets": targets}


def _single_line(text: str, limit: int) -> bool:
    # Native HTML maxlength counts UTF-16 units, including two for an emoji.
    return (
        not any(c in text for c in "\r\n")
        and len(text.encode("utf-16-le")) <= limit * 2
    )


def append(
    db: sqlite3.Connection,
    id: str,
    version: int,
    target: str,
    label: str,
    text: str,
    now: float,
) -> Data:
    """Apply one owner-confirmed addition against the previewed version."""
    kind, title, current, raw = _row(db, id)
    if type(version) is not int or version != current:
        raise Conflict("这份记录已经更新。请重新选择要添加的位置。")
    if (
        not isinstance(text, str)
        or not isinstance(label, str)
        or not isinstance(target, str)
    ):
        raise SourceError("请确认要添加的内容和位置。")
    label, text = label.strip(), text.strip()
    if not (label or text):
        raise SourceError("请先选择一条有内容的记录。")
    value = json.loads(raw)
    key = uuid4().hex
    if kind == "habit-tracker" and target == id:
        label = " · ".join(filter(None, (label, text)))
        text = ""
        if not _single_line(label, 70):
            raise SourceError("习惯名称会合并标题和正文，请选不超过 70 字的单行内容。")
        board = value.setdefault(kind, {"schema": 1, "lang": "zh-CN", "habits": []})
        board["habits"].append(
            {
                "id": key,
                "name": label,
                "template": None,
                "icon": "Sun",
                "color": "#709fb1",
                "time": "",
                "days": list(range(7)),
                "start": date.fromtimestamp(now).isoformat(),
                "checks": {},
            }
        )
    elif kind == "travel-journal":
        trip_id, _, day = target.rpartition(":")
        trips = value.get(kind, {}).get("trips", [])
        trip = next((tr for tr in trips if tr["id"] == trip_id), None)
        try:
            valid = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not trip or not valid or not trip["start"] <= day <= trip["end"]:
            raise SourceError("请重新选择旅程和日期。")
        if not label and _single_line(text, 120):
            label, text = text, ""
        label = label or "来自 DQX 的安排"
        if not _single_line(label, 120) or len(text.encode("utf-16-le")) > 8000:
            raise SourceError(
                "行程标题限单行 120 字，备注最多 4000 字。请缩短后再添加。"
            )
        trip["activities"].append(
            {
                "id": key,
                "date": day,
                "time": "",
                "title": label,
                "place": "",
                "note": text,
            }
        )
        title = f"{trip['title']} · {day}"
    else:
        raise SourceError("这份记录不支持添加这条内容。")
    saved = save(db, id, version, value, now)
    return {"version": saved["version"], "title": title, "label": label, "text": text}


@lru_cache(maxsize=3)
def _markup(kind: str) -> str:
    path = Path(__file__).parent / "assets" / f"{kind}.html.gz"
    return gzip.decompress(path.read_bytes()).decode("utf8")


def frame(kind: str) -> HTMLResponse:
    """Public, inert until the parent transfers a port. No owner or instance data."""
    _title(kind)
    nonce = secrets.token_urlsafe(20)
    return HTMLResponse(
        _markup(kind).replace('nonce="DQX_SCRIPT"', f'nonce="{nonce}"'),
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; sandbox allow-scripts allow-forms; frame-ancestors 'self'; "
                f"script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; img-src data: blob:; "
                "font-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
