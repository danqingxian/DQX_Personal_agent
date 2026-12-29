"""Owner-confirmed methods. The local example never enters the model projection.

Copyright 2026 Zeabur Inc. (Apache-2.0). Adapted from the Nuphos memory-native
playbook search, content identity and revision rules for DQX's SQLite events.
See nuphos/packages/{LICENSE,NOTICE}.
"""

import hashlib
import json
import re
import sqlite3
import unicodedata
from uuid import uuid4

from dqx.app import items
from dqx.runtime.events import emit, payload
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import ResourceMissing

from . import records as rec
from .compose import Data, InvalidPage, string
from .nuphos import BundleError
from .nuphos.manifest import _check_retained

# One pointer per lineage. The text and every earlier revision live in events.
_SCHEMA = """CREATE TABLE IF NOT EXISTS page_methods(
    id TEXT PRIMARY KEY, receipt INTEGER UNIQUE NOT NULL, fingerprint TEXT UNIQUE
)"""
_FIELDS = {"title": 60, "rule": 600, "when": 120, "except": 120}
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ALTERNATIVES = re.compile(r"[,、;；，\n]+")
_STALE = "这条做法已经修改，请看过新版再确认。"


async def setup(store: SQLiteStore) -> None:
    """Create the latest-revision index in the workspace's single writer."""

    def create(db: sqlite3.Connection) -> None:
        db.execute(_SCHEMA)

    await store.transaction(create)


def library(db: sqlite3.Connection) -> list[Data]:
    """Latest revision of every local method, including disabled ones, newest first."""
    rows = db.execute("SELECT receipt FROM page_methods ORDER BY receipt DESC")
    return [json.loads(payload(db, row[0])) for row in rows]


def _current(db: sqlite3.Connection, key: str) -> Data:
    row = db.execute("SELECT receipt FROM page_methods WHERE id=?", (key,)).fetchone()
    if not row:
        raise InvalidPage("找不到这条做法。")
    return json.loads(payload(db, row[0]))


def _live(db: sqlite3.Connection, cmd: Data) -> Data:
    latest = _current(db, string(cmd.get("id"), 128))
    if not latest["active"]:
        raise InvalidPage("这条做法已停用。")
    if type(cmd.get("version")) is not int or cmd["version"] != latest["version"]:
        raise InvalidPage(_STALE)
    return latest


def accept(db: sqlite3.Connection, cmd: Data) -> Data:
    """Use in the project transaction. Only these four owner-authored fields travel."""
    if not isinstance(cmd, dict) or set(cmd) != {"id", "version"}:
        raise InvalidPage("请选择一条已保存的做法。")
    selected = _live(db, cmd)
    return {name: selected[name] for name in _FIELDS}


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _tokens(value: str) -> set[str]:
    # Nuphos search-text.ts uses adjacent pairs where dictionary segmentation
    # is unavailable. Keep non-CJK words whole so 'car' never matches 'card'.
    tokens = set(re.findall(r"[^\W_]+", _CJK.sub(" ", value)))
    for run in _CJK.findall(value):
        if len(run) <= 2:
            tokens.add(run)
        else:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _terms(text: str) -> list[tuple[str, set[str]]]:
    return [
        (term, tokens)
        for item in _ALTERNATIVES.split(text)
        if (term := _normalize(item)) and (tokens := _tokens(term))
    ]


def _score(conditions: str, goal: str, words: set[str]) -> float:
    best = 0.0
    for term, wanted in _terms(conditions):
        overlap = len(wanted & words)
        if overlap == len(wanted) or (_CJK.fullmatch(term) and term in goal):
            best = max(best, 1.0 + len(wanted))
        elif overlap >= 2 and 2 * overlap >= len(wanted):
            best = max(best, overlap / len(wanted))
    return best


def suggest(db: sqlite3.Connection, goal: str) -> list[Data]:
    """Rank up to three applicable methods locally. Exceptions always win."""
    query = _normalize(string(goal, 5000, blank=True))
    terms = _tokens(query)
    if not terms:
        return []
    matches = []
    for entry in library(db):
        if not entry["active"]:
            continue
        score = _score(entry["when"], query, terms)
        if score and not _score(entry["except"], query, terms):
            matches.append((score, entry))
    # Stable order resolves a tie in favor of the most recent confirmation.
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in matches[:3]]


def _identity(project: str, fields: Data) -> str:
    # Port of playbookContentHash: order fields explicitly and fold whitespace
    # and case. Separate projects may legitimately support the same rule.
    content = [_normalize(fields[name]) for name in _FIELDS]
    serialized = json.dumps(
        [project, *content], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode()).hexdigest()[:32]


def _example(db: sqlite3.Connection, project: str, revision: object) -> str:
    try:
        item = rec.get(db, project)
    except ResourceMissing:
        raise InvalidPage("找不到用来说明这条做法的项目。") from None
    if type(revision) is not int:
        raise InvalidPage("请提供原项目的版本号。")
    if item["revision"] != revision:
        raise items.Conflict
    edition = item["state"].get("edition")
    version = f"第 {edition} 版" if edition else f"修订 {revision}"
    return f"{item['title'][:48]} · {version}"


def _save(db: sqlite3.Connection, cmd: Data, now: float) -> int:
    prior = _live(db, cmd) if "id" in cmd else None
    fingerprint = None
    if prior and cmd.get("active") is False:
        result = {**prior, "version": prior["version"] + 1, "active": False, "at": now}
    else:
        project = string(cmd.get("project"), 128)
        example = _example(db, project, cmd.get("revision"))
        fields = {
            name: string(cmd.get(name, ""), limit, blank=name == "except")
            for name, limit in _FIELDS.items()
        }
        if not _terms(fields["when"]):
            raise InvalidPage("写一个适用的场景或关键词，方便下次找到它。")
        if fields["except"] and not _terms(fields["except"]):
            raise InvalidPage("例外请填写具体场景，或留空。")
        try:
            _check_retained(fields)
        except BundleError:
            raise InvalidPage("做法中疑似有凭据，请移除后再保存。") from None
        fingerprint = _identity(project, fields)
        same = db.execute(
            "SELECT id, receipt FROM page_methods WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        if same:
            if prior is None:
                return same[1]
            if same[0] != prior["id"]:
                raise InvalidPage("这个项目已经保存了相同的做法。")
        result = {
            "id": prior["id"] if prior else uuid4().hex,
            "version": prior["version"] + 1 if prior else 1,
            "project": project,
            **fields,
            "example": example,
            "active": True,
            "at": now,
        }
    receipt = emit(db, rec.SESSION, "_methods", "page.method", result, now)
    db.execute(
        """INSERT INTO page_methods(id,receipt,fingerprint) VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET receipt=excluded.receipt, fingerprint=excluded.fingerprint""",
        (result["id"], receipt, fingerprint),
    )
    return receipt


async def act(store: SQLiteStore, cmd: Data) -> Data:
    """Create, revise or disable atomically. A retry returns the original receipt."""
    if not isinstance(cmd, dict):
        raise InvalidPage("请提供有效的做法。")
    required = {"request_id", "project", "revision", "title", "rule", "when"}
    if "id" in cmd:
        required.update({"id", "version"})
    if "active" in cmd:
        if (
            set(cmd) != {"request_id", "id", "version", "active"}
            or cmd["active"] is not False
        ):
            raise InvalidPage("停用时请只指定做法及其版本。")
    elif not required <= set(cmd) <= required | {"except"}:
        raise InvalidPage("请确认做法的名称、规则和适用场景。")
    request = string(cmd.get("request_id"), 128)
    try:
        digest = hashlib.sha256(
            json.dumps(cmd, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
    except (ValueError, TypeError, RecursionError):
        raise InvalidPage("无法读取这条做法。") from None

    def commit(db: sqlite3.Connection) -> Data:
        now = store.clock.now()
        return command(
            db,
            rec.SESSION,
            request,
            {"method": digest},
            now,
            lambda: _save(db, cmd, now),
        )

    return await store.transaction(commit)
