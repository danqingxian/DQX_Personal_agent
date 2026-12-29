import asyncio
import json
import re
import sqlite3
from typing import Any

from dqx.runtime.events import emit, select
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand, ResourceMissing, Turn

from . import computers

type Data = dict[str, Any]

# Who thinks for the bot, which computer it may use, and how the owner sees it: a
# name in their own words and a portrait. Bots saved before these existed, and callers
# that leave them out, get DQX's own harness, no computer, and the client's own naming.
DEFAULTS: Data = {"harness": "dqx", "computer": None, "label": None, "face": None}
# The portrait is a key the client maps to a picture, in the same shape as a name.
FACE = "[a-z][a-z0-9-]{0,31}"
LABEL_LIMIT = 20
HARNESSES = ("dqx", "codex")
# Tools newer than v1.0.0 that complete one a saved bot may already have.
_ADDED = {"item_open": ("plan_set", "step_done")}


class Conflict(Exception):
    pass


def validate(bot: Data) -> Data:
    if set(bot) != {
        "name",
        "persona",
        "model",
        "tools",
        "memory",
        "hosts",
        "harness",
        "computer",
        "label",
        "face",
    }:
        raise InvalidCommand
    label = bot["label"]
    if label is not None and (
        not isinstance(label, str) or not label.strip() or len(label) > LABEL_LIMIT
    ):
        raise InvalidCommand
    face = bot["face"]
    if face is not None and (not isinstance(face, str) or not re.fullmatch(FACE, face)):
        raise InvalidCommand
    if bot["harness"] not in HARNESSES:
        raise InvalidCommand
    computer = bot["computer"]
    if computer is not None and (not isinstance(computer, str) or not computer):
        raise InvalidCommand
    if bot["harness"] == "codex" and computer is None:
        # Codex runs on the owner's Mac; without one it has nowhere to run.
        raise InvalidCommand
    if any(
        not isinstance(bot[k], str) or not bot[k].strip()
        for k in ("name", "persona", "model")
    ):
        raise InvalidCommand
    name = bot["name"]
    if (
        not re.fullmatch("[a-z][a-z0-9-]{0,31}", name)
        or name in ("shared", "owner")
        or bot["memory"] != name
    ):
        raise InvalidCommand
    for key in ("tools", "hosts"):
        values = bot[key]
        if (
            not isinstance(values, list)
            or any(not isinstance(v, str) or not v for v in values)
            or len(set(values)) != len(values)
        ):
            raise InvalidCommand
    if any(not re.fullmatch(r"[a-z0-9.-]+", host) for host in bot["hosts"]):
        raise InvalidCommand
    return bot


def definitions(db: sqlite3.Connection) -> dict[str, Data]:
    result = {}
    for row in select(db, "bot.changed", session="_bots"):
        data = json.loads(row["data"])
        bot = DEFAULTS | data["bot"]
        if data["deleted"]:
            result.pop(bot["name"], None)
        else:
            result[bot["name"]] = bot
    return result


def create(db: sqlite3.Connection, bot: Data, now: float) -> int:
    bot = validate(DEFAULTS | bot)
    if bot["name"] in definitions(db):
        raise Conflict
    _check_computer(db, bot, None)
    return emit(
        db, "_bots", bot["name"], "bot.changed", {"bot": bot, "deleted": False}, now
    )


def _complete(db: sqlite3.Connection, names: list[str], now: float) -> None:
    """Give bots saved by an older version the tools that came later, once.

    A tool that any saved version of a bot has had is the owner's to grant or take away.
    """
    seen = {
        name
        for row in select(db, "bot.changed", session="_bots")
        for name in json.loads(row["data"])["bot"]["tools"]
    }
    for bot in definitions(db).values():
        new = [
            name
            for base, later in _ADDED.items()
            if base in bot["tools"]
            for name in later
            if name in names and name not in seen
        ]
        if new:
            data = {
                "bot": bot | {"tools": sorted(bot["tools"] + new)},
                "deleted": False,
            }
            emit(db, "_bots", bot["name"], "bot.changed", data, now)


def _check_computer(db: sqlite3.Connection, bot: Data, before: str | None) -> None:
    """A bot may be bound only to a computer that is paired and not revoked. A bot
    already bound to one that was revoked since keeps its binding until changed."""
    computer = bot["computer"]
    if computer is None or computer == before:
        return
    known = computers.definitions(db).get(computer)
    if known is None or known["revoked"]:
        raise InvalidCommand("Unknown or revoked computer")


def persona(label: str, job: str, instructions: str) -> str:
    return f"Your name is 「{label}」. Your job: {' '.join(job.splitlines())}\n\n{instructions.strip()}"


def bind(
    db: sqlite3.Connection,
    session: str,
    thread: str,
    bot: str,
    now: float,
    kind: str = "main",
    parent: str | None = None,
) -> Data:
    db.execute(
        "INSERT OR IGNORE INTO threads VALUES(?,?,?,?,?,?)",
        (session, thread, bot, parent, kind, now),
    )
    return dict(
        db.execute(
            "SELECT * FROM threads WHERE session=? AND id=?", (session, thread)
        ).fetchone()
    )


class Bots:
    def __init__(self, store: SQLiteStore, main: str) -> None:
        self.store = store
        self.main = main
        self.files = store.directory / "bots"
        self.lock = asyncio.Lock()

    async def setup(self, model: str, names: list[str]) -> None:
        self.model = model

        def initialize(db: sqlite3.Connection) -> None:
            db.execute(
                """CREATE TABLE IF NOT EXISTS threads(session TEXT,id TEXT,bot TEXT,parent TEXT,kind TEXT,created_at REAL,PRIMARY KEY(session,id))"""
            )
            if not definitions(db):
                bot = validate(
                    DEFAULTS
                    | {
                        "name": self.main,
                        "persona": f"You are {'DQX' if self.main == 'dqx' else self.main}, a personal assistant. Reply in the user's language.",
                        "memory": self.main,
                        "model": model,
                        "tools": sorted(names),
                        "hosts": [],
                    }
                )
                emit(
                    db,
                    "_bots",
                    self.main,
                    "bot.changed",
                    {"bot": bot, "deleted": False},
                    self.store.clock.now(),
                )
            if self.main not in definitions(db):
                raise InvalidCommand("Missing main bot")
            _complete(db, names, self.store.clock.now())

        await self.store.transaction(initialize)
        from . import groups

        self.store.observers.extend([self.observe, groups.observe])
        await self.export()

    def observe(
        self, db: sqlite3.Connection, turn: Turn, kind: str, data: Data
    ) -> None:
        if kind == "turn.queued":
            thread = bind(db, turn.session, turn.thread, self.main, turn.created_at)
            bot = definitions(db).get(thread["bot"])
            if not bot:
                raise ResourceMissing(thread["bot"])
            data.update(bot=bot, binding=thread)
        elif kind == "item.updated" and data["revision"] == 1:
            bind(db, turn.session, data["thread"], data["bot"], turn.updated_at, "item")
        elif kind in {"timer.armed", "watch.added"} and not data["item"]:
            origin = bind(db, turn.session, turn.thread, self.main, turn.created_at)
            bind(db, turn.session, data["thread"], origin["bot"], turn.updated_at)

    async def assign(self, session: str, thread: str, request: str, bot: str) -> Data:
        """Bind a thread to a bot before anything is said in it, so the owner can talk
        to that bot alone. Binding it again to the same bot changes nothing; a thread
        already bound to another bot stays as it is."""

        def apply(db: sqlite3.Connection) -> Data:
            now = self.store.clock.now()

            def update() -> int:
                if bot not in definitions(db):
                    raise ResourceMissing(bot)
                row = db.execute(
                    "SELECT bot FROM threads WHERE session=? AND id=?",
                    (session, thread),
                ).fetchone()
                if row is not None and row["bot"] != bot:
                    raise Conflict
                binding = bind(db, session, thread, bot, now)
                return emit(
                    db, session, thread, "thread.bound", {"thread": binding}, now
                )

            return command(
                db, session, request, {"thread": thread, "bot": bot}, now, update
            )

        return await self.store.transaction(apply)

    async def all(self) -> list[Data]:
        return list((await self.store.transaction(definitions, read=True)).values())

    async def export(self) -> None:
        # Events are authoritative. A crash between commit and rename is repaired on startup.
        def save(bots: list[Data]) -> None:
            self.files.mkdir(exist_ok=True, mode=0o700)
            stale = set(self.files.glob("*.json"))
            for bot in bots:
                path = self.files / (bot["name"] + ".json")
                stale.discard(path)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(bot, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                tmp.replace(path)
            for path in stale:
                path.unlink()

        async with self.lock:
            await asyncio.to_thread(save, await self.all())

    async def change(self, method: str, request: str, name: str, patch: Data) -> Data:
        def apply(db: sqlite3.Connection) -> Data:
            now = self.store.clock.now()

            def update() -> int:
                if method == "POST":
                    if patch.get("name") != name:
                        raise InvalidCommand
                    return create(db, patch, now)
                delete = method == "DELETE"
                existing = definitions(db).get(name)
                if not existing:
                    raise ResourceMissing(name)
                if delete and (
                    name == self.main
                    or db.execute(
                        "SELECT 1 FROM threads WHERE bot=?", (name,)
                    ).fetchone()
                ):
                    raise Conflict
                bot = validate(existing | patch)
                if bot["name"] != name:
                    raise InvalidCommand
                if not delete:
                    _check_computer(db, bot, existing["computer"])
                return emit(
                    db,
                    "_bots",
                    name,
                    "bot.changed",
                    {"bot": bot, "deleted": delete},
                    now,
                )

            return command(
                db,
                "_bots",
                request,
                {"method": method, "name": name, "patch": patch},
                now,
                update,
            )

        result = await self.store.transaction(apply)
        await self.export()
        return result
