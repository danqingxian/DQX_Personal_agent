"""Strict Nuphos bot bundle v1 projection. Importing never grants a capability.

Copyright 2026 Zeabur Inc. (Apache-2.0). Adapted for DQX from Nuphos
bot-import/manifest.ts and archive.ts. See packages/ORIGIN.md.
"""

import hashlib
import re
from datetime import datetime

from . import archive
from .common import BundleError, Data
from .schedule import _EVENT_ERROR, cron, describe, interval, zone

_INVALID = "请检查 Bot 包的字段、类型和长度。"
_SETUP = "instructions memories schedules manualTasks"
_SECRET_NAME = r"(?:secret|token|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key|credential|auth(?:orization)?)"
_SECRET = re.compile(
    _SECRET_NAME
    + r"""[\w-]*["']?(?:\s*[=:]\s*|\s+)["']?(?=[\w-]*[a-z])(?=[\w-]*\d)[\w-]{20,}"""
    r"|\b(?:sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w-]{16,}"
    r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
    r"|\bBearer\s+[\w.+/=-]{12,}",
    re.IGNORECASE | re.ASCII,
)


def _object(value: object, required: str, optional: str = "") -> Data:
    fields = set(required.split())
    if not isinstance(value, dict) or not fields <= value.keys() <= fields.union(
        optional.split()
    ):
        raise BundleError("Bot 包含未知字段或缺少必填字段，请检查 v1 清单。")
    return value


def _array(value: object, limit: int, minimum: int = 0) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= limit:
        raise BundleError("Bot 包中的清单数量不符合 v1 格式。")
    return value


def _text(value: object, limit: int, *, trim: bool = False, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise BundleError(_INVALID)
    if trim:
        value = value.strip()
    # The upstream Zod lengths are measured in UTF-16 code units.
    if (
        not (empty or value)
        or len(value.encode("utf-16-le")) > 2 * limit
        or "\0" in value
    ):
        raise BundleError(_INVALID)
    return value


def _key(value: object) -> str:
    key = _text(value, 64)
    if not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", key):
        raise BundleError("包内标识只支持小写英文字母、数字和单连字符。")
    return key


def _version(value: object) -> str:
    version = _text(value, 64)
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise BundleError("模板和技能版本应使用三段数字。")
    return version


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise BundleError(_INVALID)
    return value


def _unique(keys: list[str], label: str) -> None:
    if len(set(keys)) != len(keys):
        raise BundleError(f"包中的{label}重复。")


def _check_retained(value: object) -> None:
    if isinstance(value, str) and _SECRET.search(value):
        raise BundleError("清单疑似含有凭据，请移除后再导入。")
    if isinstance(value, dict):
        for name, item in value.items():
            _check_retained(name)
            _check_retained(item)
    if isinstance(value, list):
        for item in value:
            _check_retained(item)


def _source(value: object) -> Data:
    if isinstance(value, dict) and value.get("application") == "nuphos-template":
        item = _object(value, "application templateId version")
        _key(item["templateId"])
        _version(item["version"])
        return item
    item = _object(value, "application exportedAt")
    if item["application"] != "grok-bot":
        raise BundleError("仅支持 nuphos-template 和 grok-bot 导出的包。")
    stamp = _text(item["exportedAt"], 100)
    try:
        if "T" not in stamp or datetime.fromisoformat(stamp).tzinfo is None:
            raise ValueError
    except ValueError:
        raise BundleError("导出时间须为带时区的 ISO 日期时间。") from None
    return item


def _requirement(value: object) -> Data:
    item = _object(value, "provider required reason")
    return {
        "provider": _key(item["provider"]),
        "required": _boolean(item["required"]),
        "reason": _text(item["reason"], 1000, trim=True),
    }


def _event(spec: Data) -> None:
    _object(spec, "kind event", "config payloadFilters")
    _text(spec["event"], 100)
    config = spec.get("config", {})
    if not isinstance(config, dict):
        raise BundleError(_INVALID)
    for key, value in config.items():
        _text(key, 100)
        if re.search(_SECRET_NAME + r"(?:$|[_-])", key, re.IGNORECASE):
            raise BundleError("事件配置不能携带凭据。")
        if type(value) not in (int, float):
            _text(value, 500, empty=True)
    for data in _array(spec.get("payloadFilters", []), 16):
        entry = _object(data, "path", "in notIn")
        _text(entry["path"], 200)
        for field in ("in", "notIn"):
            for match in _array(entry.get(field, []), 50):
                _text(match, 500)


def _routine(value: object) -> Data:
    item = _object(value, "key name prompt timeZone schedule", "requestedEnabled")
    zone(item["timeZone"])
    spec = item["schedule"]
    if not isinstance(spec, dict):
        raise BundleError(_INVALID)
    reason = ""
    if spec.get("kind") == "cron":
        _object(spec, "kind expression")
        expression = _text(spec["expression"], 200)
        try:
            cron(expression)
        except BundleError as error:
            reason = str(error)
    elif spec.get("kind") == "interval":
        _object(spec, "kind seconds")
        interval(spec["seconds"])
    elif spec.get("kind") == "event":
        _event(spec)
        reason = _EVENT_ERROR
    else:
        raise BundleError("无法识别的日程类型。")
    return {
        "key": _key(item["key"]),
        "name": _text(item["name"], 120, trim=True),
        "prompt": _text(item["prompt"], 8000),
        "requestedEnabled": _boolean(item.get("requestedEnabled", False)),
        "timeZone": item["timeZone"],
        "schedule": spec,
        "enabled": False,
        "supported": not reason,
        "reason": reason,
        "description": describe(item),
    }


def _setup(item: Data) -> Data:
    memories = _array(item.get("memories", []), 100)
    for memory in memories:
        _text(memory, 500, trim=True)
    tasks = _array(item.get("manualTasks", []), 100)
    for task in tasks:
        entry = _object(task, "name prompt reason")
        _text(entry["name"], 120, trim=True)
        _text(entry["prompt"], 8000, empty=True)
        _text(entry["reason"], 1000, empty=True)
    routines = [_routine(data) for data in _array(item.get("schedules", []), 64)]
    _unique([r["key"] for r in routines], "日程标识")
    return {
        "key": _key(item["key"]),
        "name": _text(item["name"], 120, trim=True),
        "instructions": _text(item.get("instructions", ""), 8000, empty=True),
        "schedules": routines,
        "memories": [],
        "manualTasks": [],
        "ignored": {"memories": len(memories), "manualTasks": len(tasks)},
    }


def _bot(value: object, template: bool) -> Data:
    item = _object(value, "key name", _SETUP + " avatar greeting skills files")
    bot = _setup(item)
    if "avatar" in item:
        archive.bundle_path(item["avatar"])
    files = _array(item.get("files", []), 5000)
    if template and (files or item.get("memories")):
        raise BundleError("模板中不能携带记忆或工作文件。")
    destinations: list[str] = []
    for file in files:
        entry = _object(file, "path destination")
        archive.bundle_path(entry["path"])
        destinations.append(
            archive.normalized(archive.bundle_path(entry["destination"]))
        )
    _unique(destinations, "文件目标")
    skills = _array(item.get("skills", []), 64)
    keys: list[str] = []
    for skill in skills:
        entry = _object(skill, "key directory", "version")
        keys.append(_key(entry["key"]))
        archive.bundle_path(entry["directory"])
        if template or "version" in entry:
            _version(entry.get("version"))
    _unique(keys, "技能标识")
    bot["ignored"].update(
        files=len(files), skills=len(skills), avatar=int("avatar" in item)
    )
    bot.update(
        greeting=_text(item["greeting"], 2000, trim=True) if "greeting" in item else "",
        files=[],
        skills=[],
    )
    return bot


def _chat(value: object, keys: set[str]) -> Data:
    item = _object(value, "key name members", _SETUP + " lead")
    members = [_key(key) for key in _array(item["members"], 100, 1)]
    _unique(members, "群聊成员")
    if not set(members) <= keys:
        raise BundleError("群聊引用了包内不存在的 Bot。")
    chat = _setup(item)
    chat["members"] = members
    if "lead" in item:
        if _key(item["lead"]) not in members:
            raise BundleError("群聊负责人必须是该群成员。")
        chat["lead"] = item["lead"]
    return chat


def _preview(payload: bytes | str | Data) -> Data:
    """Inspect JSON or ZIP. Only inert, selected schema fields leave this function."""
    data, raw, names = archive.read(payload)
    _object(data, "format version source bots", "requirements chats")
    if (
        data["format"] != "nuphos-bot-bundle"
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise BundleError("仅支持 nuphos-bot-bundle 第 1 版。")
    source = _source(data["source"])
    template = source["application"] == "nuphos-template"
    if not template and "requirements" in data:
        raise BundleError("仅模板包可以声明应用需求。")
    requirements = [
        _requirement(item) for item in _array(data.get("requirements", []), 64)
    ]
    items = _array(data["bots"], 100, 1)
    groups = _array(data.get("chats", []), 100)
    if template and (len(items) != 1 or groups):
        raise BundleError("模板包只能包含一个 Bot，且不能有群聊。")
    bots = [_bot(item, template) for item in items]
    keys = [bot["key"] for bot in bots]
    _unique(keys, "Bot 标识")
    chats = [_chat(item, set(keys)) for item in groups]
    _unique([chat["key"] for chat in chats], "群聊标识")
    if names is not None:
        archive.check_references(items, names)
    warnings: list[str] = []
    if requirements:
        warnings.append("应用需求只供核对，导入不会连接任何账户。")
    if any(any(item["ignored"].values()) for item in bots + chats):
        warnings.append("已跳过包内的记忆、文件、头像、技能和手动任务，只保留数量。")
    if any(item["schedules"] for item in bots + chats):
        warnings.append("日程默认关闭。请逐条确认周期和时区，账户事件仅供查看。")
    preview: Data = {
        "format": data["format"],
        "version": data["version"],
        "source": source,
        "requirements": requirements,
        "bots": bots,
        "chats": chats,
        "origin": {
            "builtin": False,
            "url": "",
            "license": "",
            "revision": "",
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
        "warnings": warnings,
    }
    _check_retained(preview)
    return preview


def parse_bundle(payload: bytes | str | Data) -> Data:
    """Return an inert preview. Uploaded labels are never proof of provenance."""
    result = _preview(payload)
    result["warnings"].insert(0, "来源由导入包自行声明，使用前请核对原始指令。")
    return result
