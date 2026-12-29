"""Project-bound conversations. A reply can inform a later edit, never perform it."""

import json
import re
import sqlite3
from typing import Any

from dqx.app import bots
from dqx.runtime.events import select

from . import nuphos
from .compose import Data, InvalidPage, string


def find(db: sqlite3.Connection, name: object) -> Data:
    bot = bots.definitions(db).get(string(name, 32))
    if not bot:
        raise InvalidPage("这位助手还没安装。")
    return bot


def label(bot: Data) -> str:
    match = re.match(r"Your name is 「([^」\n]+)」\. Your job: ", bot["persona"])
    return match[1] if match else bot["name"]


def preferences(db: sqlite3.Connection, bot: Data) -> list[str]:
    return [
        r[0]
        for r in db.execute(
            """SELECT text FROM memories WHERE bot=? AND status='active' AND kind='preference'
        AND json_extract(source,'$.origin')='owner' ORDER BY rowid DESC LIMIT 8""",
            (bot["memory"],),
        )
    ]


def allowed(team: Data, name: str, sources: list[Data]) -> list[Data]:
    if name == team["lead"]:
        return sources
    return [s for s in sources if s["id"] in team["scope"][name]]


def start(db: sqlite3.Connection, state: Data, raw: object) -> None:
    if not isinstance(raw, dict) or raw.get("mode") not in ("page", "answer"):
        raise InvalidPage("请选择一位助手和一种工作方式。")
    lead = find(db, raw.get("lead"))
    ids = raw.get("helpers", [])
    if not isinstance(ids, list) or len(ids) > 2:
        raise InvalidPage("一次最多请两位助手一起看。")
    helpers = [find(db, key)["name"] for key in ids]
    if len({lead["name"], *helpers}) != len(ids) + 1:
        raise InvalidPage("请给每位助手分配一个角色。")
    if raw["mode"] == "answer" and state["watch"]:
        raise InvalidPage("对话暂不自动跟进。先做成一页，再开启。")
    # Resolve the entry form's temporary positions once. A later removal or a
    # new attachment in the same position must never inherit another grant.
    scopes = raw.get("scope", {})
    sources = state.get("sources", [])
    if not isinstance(scopes, dict) or not set(scopes) <= set(helpers):
        raise InvalidPage("请为本次小队里的帮手分配资料。")
    grants: dict[str, list[str]] = {}
    for key in helpers:
        selected = scopes.get(key, [])
        if (
            not isinstance(selected, list)
            or not all(type(n) is int and 0 <= n < len(sources) for n in selected)
            or len(set(selected)) != len(selected)
        ):
            raise InvalidPage("资料范围已变化，请重新核对。")
        grants[key] = [sources[n]["id"] for n in selected]
    state["team"] = {
        "scope": grants,
        "lead": lead["name"],
        "name": label(lead),
        "mode": raw["mode"],
        "helpers": helpers,
    }
    if set(raw) - {"lead", "mode", "helpers", "scope"}:
        raise InvalidPage("请在页面整理好后单独设置定期整理。")


def set_routine(state: Data, now: float, enabled: object) -> None:
    if not (routine := state.get("routine")) or type(enabled) is not bool:
        raise InvalidPage("找不到这次的例行任务。")
    due = (
        nuphos.next_due(routine["spec"], now, routine["timeZone"]) if enabled else None
    )
    routine.update(enabled=enabled, due=due)


def cadence(state: Data, now: float, cmd: Data) -> None:
    days = cmd.get("days")
    if (
        not isinstance(days, list)
        or not 1 <= len(days) <= 7
        or not all(type(d) is int and 0 <= d <= 6 for d in days)
        or len(set(days)) != len(days)
    ):
        raise InvalidPage("请至少选择一周中的一天。")
    days = sorted(days)
    time = string(cmd.get("time"), 5)
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time):
        raise InvalidPage("请按 24 小时制选择时间。")
    zone = string(cmd.get("timeZone"), 100)
    hour, minute = map(int, time.split(":"))
    weekday = "*" if len(days) == 7 else ",".join(map(str, days))
    pattern = f"{minute} {hour} * * {weekday}"
    prefix = (
        "每天"
        if len(days) == 7
        else "工作日"
        if days == [1, 2, 3, 4, 5]
        else "每周" + "、".join("日一二三四五六"[n] for n in days)
    )
    name = prefix + " " + time
    spec = {
        "key": "personal",
        "name": name,
        "schedule": {"kind": "cron", "expression": pattern},
        "prompt": string(cmd.get("prompt"), 600),
    }
    state["routine"] = {
        "key": "personal",
        "name": name,
        "timeZone": zone,
        "enabled": True,
        "spec": spec,
        "time": time,
        "days": days,
        "due": nuphos.next_due(spec, now, zone),
    }


def entries(db: sqlite3.Connection, item: Data, *, limit: int = 80) -> list[Data]:
    rows = select(
        db, "page.activity", session="pages", match=("id", item["id"]), recent=limit
    )
    return list(reversed([json.loads(r["data"])["entry"] for r in rows]))


def entry(kind: str, name: str, text: str, at: float) -> Data:
    return {"kind": kind, "name": name, "text": text, "at": at}


def context(db: sqlite3.Connection, item: Data) -> Data:
    # Only answers to the current task travel with its follow-ups. Private
    # notes and other tasks are deliberately outside the context boundary.
    records = entries(db, item, limit=40)
    dialog = [
        {k: r[k] for k in ("kind", "name", "text")}
        | (
            {"答复中的材料编号": dict(enumerate(r["materialIds"], 1))}
            if r.get("materialIds")
            else {}
        )
        for r in records
        if r["kind"] in ("answer", "question")
    ]
    return {"同一件事里最近的交流": dialog[-10:]}


def projection(db: sqlite3.Connection, item: Data) -> Data:
    state = item["state"]
    if "team" not in state:
        return {}
    info = state["team"].copy()
    info["entries"] = entries(db, item)
    if routine := state.get("routine"):
        info["routine"] = {k: v for k, v in routine.items() if k != "spec"}
        info["routine"]["prompt"] = routine["spec"]["prompt"]
    return {"team": info}


def author(db: sqlite3.Connection, item: Data) -> Data:
    state = item["state"]
    if not (team := state.get("team")):
        return {}
    profile = find(db, team["lead"])
    data: dict[str, Any] = {
        "助手名": label(profile),
        "助手角色参考": profile["persona"],
        "主人让这位助手记住": preferences(db, profile),
        **context(db, item),
    }
    if routine := state.get("routine"):
        data["本次例行事项"] = routine["spec"]["prompt"]
        data["目标时区"] = routine["timeZone"]
    return data
