"""Owner uploads. Only the current bytes live in SQLite. Receipts contain metadata."""

import base64
import hashlib
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from dqx.app.sources import SourceError, office
from dqx.runtime.events import emit
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import ResourceMissing

from .compose import Data, InvalidPage, string

SCHEMA = """CREATE TABLE IF NOT EXISTS uploads(
ref TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT NOT NULL,
updated_at REAL NOT NULL, content BLOB NOT NULL)"""
_EXTENSIONS = {
    ".txt",
    ".csv",
    ".md",
    ".ics",
    ".eml",
    ".json",
    ".tsv",
    ".markdown",
} | office.EXTENSIONS
_LIMIT = 1024 * 1024


def _filename(value: object) -> str:
    name = string(value, 255)
    if (
        name != value
        or name.startswith(".")
        or Path(name).name != name
        or "\\" in name
        or Path(name).suffix.lower() not in _EXTENSIONS
    ):
        raise InvalidPage("请选择单个 XLSX、DOCX、文本、表格、邮件或日历文件。")
    return name


def attach(db: sqlite3.Connection, source: Data) -> None:
    row = db.execute(
        "SELECT name FROM uploads WHERE ref=?", (source["ref"],)
    ).fetchone()
    if not row:
        raise InvalidPage("找不到这份文件，请重新上传。")
    source["name"] = row[0]


def read(db: sqlite3.Connection, ref: str) -> bytes:
    row = db.execute("SELECT content FROM uploads WHERE ref=?", (ref,)).fetchone()
    if not row:
        raise SourceError("文件已收回。请重新上传，或移除这个来源。")
    return row[0]


def listing(db: sqlite3.Connection) -> list[Data]:
    watched = {
        source["ref"]
        for row in db.execute(
            "SELECT state FROM items WHERE session='pages' AND json_extract(state,'$.watch')=1"
        )
        for source in json.loads(row[0])["sources"]
        if source["type"] == "file"
    }
    return [
        dict(row) | {"watched": row["ref"] in watched}
        for row in db.execute(
            "SELECT ref,name,digest,updated_at FROM uploads ORDER BY updated_at DESC,rowid DESC"
        )
    ]


async def change(store: SQLiteStore, method: str, ref: str | None, body: Data) -> Data:
    request = string(body.get("request_id"), 128)
    expected = {"request_id"}
    if method == "POST":
        expected.add("name")
    if method != "DELETE":
        expected.add("content")
    if set(body) != expected:
        raise InvalidPage("请只提交文件名和内容，更新时只需内容。")
    name = _filename(body["name"]) if method == "POST" else None
    content = b""
    if method != "DELETE":
        raw = body["content"]
        if not isinstance(raw, str) or len(raw) > ((_LIMIT + 2) // 3) * 4:
            raise InvalidPage("请上传不超过 1 MiB 的文件。")
        try:
            content = base64.b64decode(raw, validate=True)
        except ValueError:
            raise InvalidPage("文件内容需要使用有效的 base64 编码。") from None
        if len(content) > _LIMIT:
            raise InvalidPage("单份文件不能超过 1 MiB。")
    digest = hashlib.sha256(content).hexdigest()

    def commit(db: sqlite3.Connection) -> Data:
        now = store.clock.now()

        def write() -> int:
            key = ref or uuid4().hex
            if method == "DELETE":
                if not db.execute("DELETE FROM uploads WHERE ref=?", (key,)).rowcount:
                    raise ResourceMissing
                return emit(db, "pages", "files", "file.deleted", {"ref": key}, now)
            if method == "POST":
                db.execute(
                    "INSERT INTO uploads VALUES(?,?,?,?,?)",
                    (key, name, digest, now, content),
                )
            elif not db.execute(
                "UPDATE uploads SET digest=?,updated_at=?,content=? WHERE ref=?",
                (digest, now, content, key),
            ).rowcount:
                raise ResourceMissing
            saved = next(f for f in listing(db) if f["ref"] == key)
            return emit(db, "pages", "files", "file.saved", saved, now)

        return command(
            db,
            "pages",
            request,
            {"file": ref, "method": method, "name": name, "digest": digest},
            now,
            write,
        )

    return await store.transaction(commit)
