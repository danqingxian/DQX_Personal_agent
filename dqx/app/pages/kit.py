"""Share a way of working. The sender's project never becomes the export object."""

import asyncio
import json
import re
import secrets
import sqlite3
import unicodedata
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

from dqx.app import bots, items
from dqx.runtime.events import emit, select
from dqx.runtime.signals import command
from dqx.runtime.types import ResourceMissing

from . import library, nuphos, spaces, templates
from . import records as rec
from .compose import KINDS, Data, InvalidPage, string

FORMAT = "dqx-kit-1"
_MAX_BYTES = 32 * 1024
_NEEDS = {
    "document",
    "mail",
    "calendar",
    "text",
    "table",
    "github",
    "feed",
    "page",
    "weather",
    *(app["id"] for app in spaces.catalog()),
}
_PLACEHOLDERS = (
    ("主笔", "整合本次资料和同伴意见，把可直接用的结果写成一页。"),
    ("核对搭档", "独立核对关键条件和出处，指出缺少的依据。"),
    ("比较搭档", "从代价和可行性复核备选，给出会改变结论的条件。"),
)
_WARNINGS = [
    "只传公开文字、分工、资料类型和页面结构。请逐字核对手写内容，删掉私人信息。",
    "安装不会连接账户、选择材料、调用模型或开启作息。需要的资料由接收者自己选。",
]
_PRIVATE = re.compile(
    r"[/\\]|(?:mailto|file|https?|data|javascript):|[\w.+%-]+@[\w.-]+"
    r"|(?:[a-z0-9-]+\.)+[a-z]{2,}(?![a-z])|(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?:member-|m)[0-9a-f]{12,}|[0-9a-f]{24,}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
    r"|(?:token|password|passwd|secret|api[_-]?key|authorization)\s*[:=]\s*\S",
    re.IGNORECASE,
)


def _public(value: object, limit: int, *, multiline: bool = False) -> str:
    text = string(value, limit).replace("\r\n", "\n")
    inspected = unicodedata.normalize("NFKC", text)
    if _PRIVATE.search(inspected) or any(
        unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"}
        and not (multiline and c == "\n")
        for c in inspected
    ):
        raise InvalidPage(
            "请用公开文字，去掉链接、路径、斜杠、邮箱、凭据、内部编号或隐藏字符。"
        )
    return text


def _choices(raw: object, allowed: set[str], minimum: int, maximum: int) -> list[str]:
    if (
        not isinstance(raw, list)
        or not minimum <= len(raw) <= maximum
        or any(not isinstance(v, str) or v not in allowed for v in raw)
        or len(set(raw)) != len(raw)
    ):
        raise InvalidPage("工作包的资料类型或页面模块无效，请检查数量、类型和重复项。")
    return raw


def _clock(raw: object) -> Data:
    if not isinstance(raw, dict):
        raise InvalidPage("作息必须是周期设置。")
    if raw.get("kind") == "cron" and set(raw) == {"kind", "expression"}:
        schedule = {
            "kind": "cron",
            "expression": " ".join(string(raw["expression"], 200).split()),
        }
    elif raw.get("kind") == "interval" and set(raw) == {"kind", "seconds"}:
        schedule = {"kind": "interval", "seconds": raw["seconds"]}
    else:
        raise InvalidPage(
            "作息只能带时间规则，不能带时区、账户事件、提示词或启用状态。"
        )
    nuphos.next_due({"schedule": schedule}, 0)
    return schedule


def _need(source: Data, apps: dict[str, str]) -> str:
    if source["type"] == "space":
        kind = apps.get(source["instance"])
        if not kind or kind not in _NEEDS:
            raise InvalidPage("原项目的一项应用已失效，请先核对资料。")
        return kind
    kind = source.get("kind")
    if kind in {"mail", "calendar", "github", "page", "feed", "weather"}:
        return kind
    if source["type"] == "url":
        return "page"
    suffix = source.get("name", "").lower().rpartition(".")[2]
    if suffix in {"csv", "tsv", "xlsx"}:
        return "table"
    if suffix in {"ics", "eml"}:
        return "calendar" if suffix == "ics" else "mail"
    return "text" if source["type"] == "text" else "document"


def _draft(db: sqlite3.Connection, cmd: Data) -> Data:
    try:
        project = rec.get(db, string(cmd.get("project"), 128))
    except ResourceMissing:
        raise InvalidPage("找不到原项目。") from None
    if type(cmd.get("revision")) is not int or project["revision"] != cmd["revision"]:
        raise items.Conflict
    state = project["state"]
    recipe = library.method(state.get("page") or {"sections": [{"kind": "note"}]})
    team = state.get("team", {})
    members = [team.get("lead", project["bot"]), *team.get("helpers", [])]
    # Only code-owned public defaults can supply text. A custom name, role,
    # method or even the prompt behind a daily timer can itself be private.
    roles = []
    directory = bots.definitions(db)
    origins = templates.origins(db)
    for index, key in enumerate(members):
        if key not in directory:
            raise InvalidPage("原项目的一位助手已失效，请先核对成员。")
        name, task = _PLACEHOLDERS[index]
        role = {"name": name, "task": task}
        if template := origins.get(key):
            role["template"] = template
        roles.append(_role(role))
    sources = state.get("sources", [])
    apps = (
        {app["id"]: app["kind"] for app in spaces.instances(db)}
        if any(s["type"] == "space" for s in sources)
        else {}
    )
    public = {
        "format": FORMAT,
        "title": recipe["name"],
        "rule": recipe["instructions"],
        "roles": roles,
        "needs": list(dict.fromkeys(_need(source, apps) for source in sources)),
        "sections": recipe["sections"],
    }
    result: Data = {
        "kit": public,
        "warnings": [
            *_WARNINGS,
            "私有助手使用通用分工。请手写愿意公开的名字、做法和职责。",
        ],
    }
    spec = state.get("routine", {}).get("spec", {}).get("schedule", {})
    if spec.get("kind") in ("interval", "cron"):
        result["optionalRoutine"] = _clock(spec)
    return result


def _object(pairs: list[tuple[str, object]]) -> Data:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidPage("工作包里有重复字段。")
    return result


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def _read(body: Data) -> Data:
    try:
        if set(body) == {"kit"} and isinstance(body["kit"], dict):
            raw = _canonical(body["kit"])
        elif set(body) == {"payload"} and isinstance(body["payload"], str):
            raw = body["payload"].encode()
        else:
            raise InvalidPage("请选择工作包 JSON，或提交一份公开草稿。")
        if len(raw) > _MAX_BYTES:
            raise InvalidPage("工作包不能超过 32 KiB。")
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object)
    except InvalidPage:
        raise
    except (ValueError, TypeError, RecursionError):
        raise InvalidPage("无法读取工作包，请检查 UTF-8 JSON。") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise InvalidPage("请选择 DQX 的团队工作包。")
    fields = {"format", "title", "rule", "roles", "needs", "sections"}
    if not fields <= set(data) <= fields | {"routine"}:
        raise InvalidPage("工作包字段不完整，或带有不允许的额外内容。")
    return data


def _role(raw: object) -> Data:
    if not isinstance(raw, dict) or not {"name", "task"} <= set(raw) <= {
        "name",
        "task",
        "template",
    }:
        raise InvalidPage("每位助手只需公开名字、职责和可选的内置模板引用。")
    role = {
        "name": _public(raw["name"], 40),
        "task": _public(raw["task"], 800, multiline=True),
    }
    if "template" in raw:
        ref = string(raw["template"], 100)
        if ref not in {t["id"] + "@" + t["version"] for t in nuphos.catalog()}:
            raise InvalidPage("本机没有这个版本的内置模板，请移除引用或换用相同版本。")
        role["template"] = ref
    return role


def _resolve(pack: Data, index: int) -> Data:
    """Validate public tasks with the bundle schema. Never ingest an upstream account or schedule."""
    role = pack["roles"][index]
    instructions = (
        f"团队做法「{pack['title']}」\n{pack['rule']}\n本次分工：{role['task']}"
    )
    if index == 0:
        for helper in pack["roles"][1:]:
            instructions += f"\n协作者 {helper['name']}：{helper['task']}"
    bot: Data = {
        "key": "participant",
        "name": role["name"],
        "instructions": instructions,
    }
    if index == 0 and "routine" in pack:
        bot["schedules"] = [
            {
                "key": "review",
                "name": pack["title"],
                "timeZone": "UTC",
                "prompt": "按选定的做法复核本次资料，更新这一页，说明有什么变化。",
                "schedule": pack["routine"],
            }
        ]
    # Use a local, one-role manifest to run the same capability and size gates
    # as template installation. Its synthetic source is never emitted.
    validated = nuphos.parse_bundle(
        {
            "format": "nuphos-bot-bundle",
            "version": 1,
            "source": {
                "application": "nuphos-template",
                "templateId": "local-role",
                "version": "1.0.0",
            },
            "bots": [bot],
        }
    )["bots"][0]
    persona = nuphos.bot_instructions(validated)
    if "template" in role:
        key = role["template"].split("@")[0]
        base = nuphos.builtin(key)["bots"][0]
        persona = nuphos.bot_instructions(base) + "\n\n" + persona
    return {
        "name": role["name"],
        "instructions": persona,
        "routines": validated["schedules"],
    }


def _inspect(body: Data) -> Data:
    data = _read(body)
    roles = data["roles"]
    if not isinstance(roles, list) or not 1 <= len(roles) <= 3:
        raise InvalidPage("请指定一位主笔和最多两位协作者。")
    pack: Data = {
        "format": FORMAT,
        "title": _public(data["title"], 60),
        "rule": _public(data["rule"], 600, multiline=True),
        "roles": [_role(role) for role in roles],
        "needs": _choices(data["needs"], _NEEDS, 0, 8),
        "sections": _choices(data["sections"], set(KINDS), 1, len(KINDS)),
    }
    if len({r["name"].casefold() for r in pack["roles"]}) != len(roles):
        raise InvalidPage("公开的助手名不能重复。")
    if "routine" in data:
        pack["routine"] = _clock(data["routine"])
    members = [_resolve(pack, i) for i in range(len(roles))]
    recipe = library.method({"sections": [{"kind": kind} for kind in pack["sections"]]})
    recipe.update(name=pack["title"], instructions=pack["rule"])
    return {
        "kit": pack,
        "roles": members,
        "recipe": recipe,
        "warnings": list(_WARNINGS),
    }


def _installed(db: sqlite3.Connection, key: str) -> int | None:
    row = select(
        db, "kit.installed", session="_kits", match=("id", key), latest=True
    ).fetchone()
    return row["id"] if row else None


def _install(db: sqlite3.Connection, offer: Data, model: str, now: float) -> int:
    pack = offer["kit"]
    key = sha256(_canonical(pack)).hexdigest()
    if receipt := _installed(db, key):
        return receipt
    count = len(bots.definitions(db))
    if count + len(offer["roles"]) > 64:
        raise InvalidPage("本机最多保留 64 位助手，未安装这个工作包。")
    keys = []
    for role, resolved in zip(pack["roles"], offer["roles"], strict=True):
        member = role | {
            "id": "member-" + uuid4().hex[:12],
            "summary": role["task"],
            "instructions": resolved["instructions"],
        }
        keys.append(templates.install(db, model, member, now)["name"])
    result: Data = {
        "id": key,
        "title": pack["title"],
        "names": [role["name"] for role in pack["roles"]],
        "needs": pack["needs"],
        "team": {"mode": "page", "lead": keys[0], "helpers": keys[1:]},
        "recipe": offer["recipe"],
    }
    if "routine" in pack:
        result["routine"] = offer["roles"][0]["routines"][0]
    return emit(db, "_kits", "index", "kit.installed", result, now)


class Kits:
    """Previews stay in process. Installation and its receipt share one transaction."""

    def __init__(self, directory: bots.Bots) -> None:
        self.directory = directory
        self.store = directory.store
        self._offers: dict[str, tuple[float, Data]] = {}

    async def library(self) -> list[Data]:
        def read(db: sqlite3.Connection) -> list[Data]:
            return [
                json.loads(row["data"])
                for row in select(db, "kit.installed", session="_kits")
            ][::-1]

        return await self.store.transaction(read, read=True)

    async def act(self, action: str, body: Data) -> Data:
        if not isinstance(body, dict):
            raise InvalidPage("请提供工作包操作。")
        try:
            if action == "draft" and set(body) == {"project", "revision"}:
                return await self.store.transaction(
                    lambda db: _draft(db, body), read=True
                )
            if action == "preview":
                offer = await asyncio.to_thread(_inspect, body)
                key = sha256(_canonical(offer["kit"])).hexdigest()
                installed = await self.store.transaction(
                    lambda db: _installed(db, key) is not None, read=True
                )
                if len(self._offers) >= 8:
                    self._offers.pop(next(iter(self._offers)))
                token = secrets.token_urlsafe(24)
                self._offers[token] = (self.store.clock.now(), offer)
                return {**deepcopy(offer), "preview": token, "installed": installed}
        except nuphos.BundleError as exc:
            raise InvalidPage(str(exc)) from None
        if (action, set(body)) not in (
            ("export", {"preview"}),
            ("install", {"preview", "request_id"}),
        ):
            raise InvalidPage("请重新预览工作包并确认操作。")
        token = string(body["preview"], 80)
        existing = self._offers.get(token)

        def confirmed() -> Data:
            if existing is None or not 0 <= self.store.clock.now() - existing[0] < 900:
                raise InvalidPage("预览已失效，请重新核对工作包后再确认。")
            return existing[1]

        if action == "export":
            return deepcopy(confirmed()["kit"])
        rid = string(body["request_id"], 128)

        def commit(db: sqlite3.Connection) -> Data:
            now = self.store.clock.now()
            return command(
                db,
                "_kits",
                rid,
                {"preview": sha256(token.encode()).hexdigest()},
                now,
                lambda: _install(db, confirmed(), self.directory.model, now),
            )

        saved = await self.store.transaction(commit)
        await self.directory.export()
        return saved
