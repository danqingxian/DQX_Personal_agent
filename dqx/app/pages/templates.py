"""Template previews are inert. Installation creates ordinary directory bots."""

import asyncio
import base64
import json
import secrets
import sqlite3
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

from dqx.app import bots
from dqx.runtime.events import emit, select
from dqx.runtime.signals import command

from . import nuphos
from .compose import Data, InvalidPage, string


def install(db: sqlite3.Connection, model: str, member: Data, now: float) -> Data:
    name = member["id"]
    label = member["name"]
    if "」" in label or len(label.splitlines()) != 1:
        raise InvalidPage("助手名不能包含换行或右引号。")
    bot = bots.DEFAULTS | {
        "name": name,
        "persona": bots.persona(label, member["summary"], member["instructions"]),
        "model": model,
        "memory": name,
        "tools": [],
        "hosts": [],
    }
    bots.create(db, bot, now)
    if template := member.get("template"):
        emit(db, "_bots", name, "template.bound", {"template": template}, now)
    return bot


def origins(db: sqlite3.Connection) -> dict[str, str]:
    # Reusing a deleted name or editing a persona cannot confer a template
    # identity. Only a verified installation supplies a reference for export.
    refs = {}
    for row in select(db, "template.bound", "bot.changed", session="_bots"):
        if row["type"] == "template.bound":
            refs[row["thread"]] = json.loads(row["data"])["template"]
        elif json.loads(row["data"])["deleted"]:
            refs.pop(row["thread"], None)
    return refs


def _pack(raw: Data) -> Data:
    origin = raw["origin"]
    source = raw.get("source") or {}
    version = str(source.get("version", ""))
    result = []
    for bot in raw["bots"]:
        person = {
            "id": "member-" + uuid4().hex[:12],
            "name": bot["name"],
            "summary": bot.get("greeting", "")[:180] or bot["instructions"][:140],
            "instructions": nuphos.bot_instructions(bot),
            "origin": "Nuphos Templates" if origin["builtin"] else "导入的 Nuphos 模板",
            "version": version,
        }
        person["requirements"] = [r["provider"] for r in raw.get("requirements", [])]
        person["routines"] = bot["schedules"]
        result.append(person)
    return {
        "preview": secrets.token_urlsafe(24),
        "bots": result,
        "warnings": raw["warnings"],
        "source": origin.get("url") or "你提供的文件",
        "revision": origin.get("revision") or origin["sha256"],
    }


def _inspect(cmd: Data) -> Data:
    if "id" in cmd:
        key = string(cmd["id"], 100)
        packed = _pack(nuphos.builtin(key))
        card = next(t for t in nuphos.catalog() if t["id"] == key)
        packed["bots"][0].update(
            template=key + "@" + card["version"], summary=card["summary"]
        )
        return packed
    payload = string(cmd.get("payload"), 6 * 1024**2)
    try:
        raw = base64.b64decode(payload, validate=True)
    except ValueError:
        raise InvalidPage("请选择有效的模板文件。") from None
    if len(raw) > 4 * 1024**2:
        raise InvalidPage("请选择不超过 4 MiB 的模板。")
    return _pack(nuphos.parse_bundle(raw))


class Templates:
    def __init__(self, directory: bots.Bots) -> None:
        self.directory = directory
        self.offers: dict[str, tuple[float, Data]] = {}

    async def preview(self, body: Data) -> Data:
        offer = await asyncio.to_thread(_inspect, body)
        if len(self.offers) >= 8:
            self.offers.pop(next(iter(self.offers)))
        self.offers[offer["preview"]] = (self.directory.store.clock.now(), offer)
        return deepcopy(offer)

    async def install(self, body: Data) -> list[Data]:
        store = self.directory.store
        token = string(body.get("preview"), 80)
        rid = string(body.get("request_id"), 128)
        if set(body) != {"request_id", "preview"}:
            raise InvalidPage("请确认已预览的模板。")

        def commit(db: sqlite3.Connection) -> Data:
            now = store.clock.now()

            def apply() -> int:
                offer = self.offers.get(token)
                if not offer or not 0 <= now - offer[0] < 900:
                    raise InvalidPage("预览已过期。请重新检查文件再安装。")
                members = offer[1]["bots"]
                known = bots.definitions(db)
                if len(members) + len(known) > 64:
                    raise InvalidPage("最多保留 64 位助手。")
                if any(m["id"] in known for m in members):
                    raise InvalidPage("这份预览已经安装。")
                result = [
                    install(db, self.directory.model, m, now)
                    | {"routines": m["routines"]}
                    for m in members
                ]
                return emit(
                    db,
                    "_bots",
                    "templates",
                    "template.installed",
                    {"bots": result},
                    now,
                )

            return command(
                db,
                "_bots",
                rid,
                {"template": sha256(token.encode()).hexdigest()},
                now,
                apply,
            )

        receipt = await store.transaction(commit)
        await self.directory.export()
        return receipt["bots"]
