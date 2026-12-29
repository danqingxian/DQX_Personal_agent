"""One durable command path for user changes, work requests, and restorations."""

import asyncio
import hashlib
import json
import sqlite3
from uuid import uuid4

from dqx.app import bots, items
from dqx.runtime.events import cursor, emit
from dqx.runtime.runtime import Runtime
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import TurnClosed

from . import collaboration, files, materials, methods, observer, page
from . import records as rec
from .compose import KINDS, Data, InvalidPage, string

FORMAT = "dqx-method-1"
_ACTIONS = {
    "intro",
    "choose",
    "toggle",
    "reconcile",
    "edit",
    "add",
    "remove",
    "keep",
    "unlock",
    "accept",
}
_METHODS = {
    "choice": "给出有取舍的备选，选一项就改好相关安排和草稿。",
    "timeline": "按时间排好，写出衔接所需的间隔，留一手备选。",
    "checklist": "拆成能一件件办完的事，保留已经勾过的。",
    "draft": "写好能直接使用的正文，没确认的地方用询问语气。",
    "note": "用具体事实讲清判断，写明还有什么没确定。",
    "table": "把备选按相同口径放在一起，给关键数字附上原文。",
}


def method(project: Data) -> Data:
    # Build from a closed vocabulary. No user text, source, ID or model string
    # is copied, even if the page itself was created from an imported method.
    kinds = list(dict.fromkeys(s["kind"] for s in project["sections"]))
    return {
        "format": FORMAT,
        "name": "帮我选，也帮我往下排" if "choice" in kinds else "替我跟进这件事",
        "instructions": "\n".join(_METHODS[k] for k in kinds),
        "sections": kinds,
    }


def _import(raw: object) -> Data:
    if (
        not isinstance(raw, dict)
        or raw.get("format") != FORMAT
        or set(raw) != {"name", "format", "instructions", "sections"}
    ):
        raise InvalidPage("请选择 DQX 导出的做法文件，不能附带材料和连接。")
    sections = raw["sections"]
    if (
        not isinstance(sections, list)
        or len(sections) > 12
        or any(k not in KINDS for k in sections)
    ):
        raise InvalidPage("做法包含未知的模块。")
    return {
        "format": FORMAT,
        "name": string(raw["name"], 80),
        "instructions": string(raw["instructions"], 2400),
        "sections": sections,
    }


def _watch(value: object, sources: list[Data]) -> bool:
    if not isinstance(value, bool):
        raise InvalidPage("请选择是否持续跟进。")
    if value and not any(m["type"] in {"file", "url", "space"} for m in sources):
        raise InvalidPage("请先选择上传文件、记录或公开链接。")
    return value


def _new(
    db: sqlite3.Connection,
    cmd: Data,
    attachments: list[Data],
    now: float,
    sample: Data | None,
    main: str,
) -> Data:
    if "rule" in cmd:
        if not sample or len(attachments) != 1 or cmd.get("watch") is not True:
            raise InvalidPage("预览已过期，请重新读一次资料。")
        goal = string(cmd.get("goal"), 60)
    else:
        goal = string(cmd.get("goal"), 5000)
    state: Data = {
        "goal": goal,
        "watch": _watch(cmd.get("watch", False), attachments),
        "sources": attachments,
        "edition": 0,
        "archived": False,
        "done": [],
        "removed": [],
        "choices": {},
        "edits": {},
        "changes": [],
        "headline": "",
        "requests": [],
    }
    if sample:
        observer.prepare(state, sample, cmd)
    else:
        if "recipe" in cmd:
            state["recipe"] = _import(cmd["recipe"])
        if "method" in cmd:
            state["method"] = methods.accept(db, cmd["method"])
        if "team" in cmd:
            collaboration.start(db, state, cmd["team"])
    lead = state["team"]["lead"] if "team" in state else main
    item = items.insert(db, rec.SESSION, uuid4().hex, lead, goal[:32], state, now)
    bots.bind(db, rec.SESSION, item["thread"], lead, now, "item")
    emit(db, rec.SESSION, item["thread"], "item.updated", item, now)
    if sample:
        observer.record(db, item, now)
        rec.ready(
            db, item, now, checked=sample["at"], retry=now + observer.interval(state)
        )
    else:
        rec.schedule(db, item, now, "create")
    return item


def _restore(db: sqlite3.Connection, item: Data, cmd: Data, now: float) -> None:
    number = cmd.get("target")
    if type(number) is not int or not (
        found := rec.editions(db, item["id"], revision=number)
    ):
        raise InvalidPage("找不到这个版本。")
    old = page.view(item["state"])
    earlier = found[0]
    for field in ("page", "edits", "done", "removed", "choices"):
        item["state"][field] = earlier[field]
    item["state"]["intro"] = earlier.get("intro", {})
    _verify_refs(item["state"])
    updated = rec.save(
        db,
        item,
        now,
        changes=page.diff(old, page.view(item["state"])),
        headline=f"回到第 {earlier['edition']} 版的内容，保留现有资料与跟进设置。",
    )
    rec.ready(db, updated, now)


def _verify_refs(state: Data) -> None:
    material = {m["id"]: m["text"] for m in state["sources"]}
    for _, row in page.index(state.get("page", {})).values():
        row["refs"] = [
            r for r in row["refs"] if r["quote"] in material.get(r["source"], "")
        ]


def _note(db: sqlite3.Connection, item: Data, cmd: Data, now: float) -> None:
    # An unload flush can overtake an earlier request. Order one editor's
    # writes without accepting a stale overwrite from a second window.
    previous = rec.last(db, item, "page.aside")
    version = previous.get("version", 0)
    writer = string(cmd.get("writer"), 80)
    step = cmd.get("step")
    if type(step) is not int or step < 1 or type(cmd.get("base")) is not int:
        raise InvalidPage("便签版本有误，请重新打开。")
    if previous.get("writer") == writer:
        if step <= previous["step"]:
            return
    elif cmd["base"] != version:
        raise items.Conflict
    text = cmd.get("text")
    string(text, 5000, blank=True)
    # Keep only the current note. No text in the edition or event stream.
    db.execute(
        "INSERT INTO page_notes VALUES(?,?) ON CONFLICT(project) DO UPDATE SET text=excluded.text",
        (item["id"], text),
    )
    rec.event(
        db,
        item,
        "page.aside",
        now,
        writer=writer,
        step=step,
        version=version + 1,
    )


def _change(
    db: sqlite3.Connection, item: Data, cmd: Data, attachments: list[Data], now: float
) -> str:
    state = item["state"]
    phase = rec.progress(db, item)
    action = cmd["action"]
    if type(cmd.get("revision")) is not int or item["revision"] != cmd["revision"]:
        raise items.Conflict
    if action == "aside" and not state["archived"]:
        _note(db, item, cmd, now)
        return ""
    if state["archived"] and action not in ("reopen", "seen"):
        raise InvalidPage("这件事已归档，请先恢复。")
    if "rule" in state:
        if action == "refresh" and state["watch"]:
            rec.ready(db, item, now, retry=now)
            return ""
        if action not in {"seen", "watch", "archive", "reopen"}:
            raise InvalidPage("这条记录只支持暂停、检查和归档。")
    if action in _ACTIONS:
        old = page.view(state)
        message = page.operate(state, cmd)
        changes = page.consequences(old, page.view(state), cmd.get("row"))
        rec.save(db, item, now, changes=changes, headline=message)
        return ""
    if action == "seen":
        rec.event(db, item, "page.seen", now, edition=state["edition"])
        return ""
    if action == "restore":
        _restore(db, item, cmd, now)
        return phase.get("turn", "")
    if action == "cadence":
        if (
            state.get("team", {}).get("mode") != "page"
            or phase["status"] in rec.BUSY
            or not state.get("page")
        ):
            raise InvalidPage("请等页面整理好再安排。")
        collaboration.cadence(state, now, cmd)
        rec.save(db, item, now)
        return ""
    if action in {"ask", "make", "routine"}:
        team = state.get("team")
        if not team:
            raise InvalidPage("请在一个有助手的任务里试试。")
        if action == "routine":
            collaboration.set_routine(state, now, cmd.get("enabled"))
            updated = rec.save(db, item, now)
            if phase.get("reason") == "routine" and not cmd.get("enabled"):
                rec.ready(db, updated, now)
                return phase.get("turn", "")
            return ""
        if phase["status"] in rec.BUSY:
            raise InvalidPage("请等当前回答完成，或先停止。")
        question = string(cmd.get("text"), 3000)
        chosen = team["lead"]
        together = False
        if action == "ask":
            chosen = collaboration.find(db, cmd.get("bot"))["name"]
            together = cmd.get("all", False)
            if (
                chosen not in [team["lead"], *team["helpers"]]
                or type(together) is not bool
                or (together and chosen != team["lead"])
            ):
                raise InvalidPage("只能请本次小队里的助手答复。")
        else:
            if len(state["requests"]) >= 40:
                raise InvalidPage("这件事已有 40 条补充，请另开一页。")
            team["mode"] = "page"
            state["requests"].append(question)
        rec.schedule(
            db,
            rec.save(db, item, now),
            now,
            action,
            message=question,
            bot=chosen,
            together=together,
        )
        return ""
    if action == "refine":
        if len(state["requests"]) >= 40:
            raise InvalidPage("这件事已经补充了 40 次，请另开一页。")
        state["requests"].append(string(cmd.get("text"), 3000))
    elif action == "attach":
        if not attachments or len(state["sources"]) + len(attachments) > 8:
            raise InvalidPage("请选择资料，合计最多 8 份。")
        state["sources"].extend(attachments)
    elif action == "detach":
        keep = [m for m in state["sources"] if m["id"] != cmd.get("source")]
        if len(keep) == len(state["sources"]):
            raise InvalidPage("这份资料已移除。")
        state["sources"] = keep
        state["watch"] = state["watch"] and any(m["type"] != "text" for m in keep)
        _verify_refs(state)
    elif action == "watch":
        if state.get("team", {}).get("mode") == "answer" and cmd.get("enabled"):
            raise InvalidPage("做成一页之后，可以开启自动跟进。")
        state["watch"] = _watch(cmd.get("enabled"), state["sources"])
    elif action in ("reopen", "archive", "stop"):
        state.update(archived=action == "archive", watch=False)
        if "routine" in state:
            collaboration.set_routine(state, now, False)
    elif action not in ("refresh", "retry"):
        raise InvalidPage("没有这个操作。")
    updated = rec.save(db, item, now)
    if action in ("stop", "watch", "archive", "reopen", "detach"):
        if (
            action == "watch"
            and phase["status"] in rec.BUSY
            and phase.get("reason") != "auto"
        ):
            return ""
        rec.ready(
            db,
            updated,
            now,
            error="已停止。可重新整理。"
            if action == "stop" and not state["edition"]
            else "",
        )
    else:
        rec.schedule(
            db,
            updated,
            now,
            action,
            message=state["requests"][-1] if action == "refine" else "",
        )
    return phase.get("turn", "")


class Library:
    def __init__(self, store: SQLiteStore, runtime: Runtime, main: str) -> None:
        self.main = main
        self.store = store
        self.runtime = runtime

    async def snapshot(self) -> Data:
        def read(db: sqlite3.Connection) -> Data:
            now = self.store.clock.now()
            pages = [rec.project(db, item, now) for item in rec.listing(db)]
            return {"cursor": cursor(db, rec.SESSION), "pages": pages}

        return await self.store.transaction(read, read=True)

    async def act(
        self, key: str | None, cmd: Data, *, sample: Data | None = None
    ) -> Data:
        rid = string(cmd.get("request_id"), 128)
        if not key and "rule" in cmd:
            attachments = [dict(sample["source"])] if sample else []
        elif not key or cmd.get("action") == "attach":
            attachments = await asyncio.to_thread(
                materials.additions, cmd.get("sources", [])
            )
        else:
            attachments = []
        if key and not isinstance(cmd.get("action"), str):
            raise InvalidPage("请选择一项操作。")
        fingerprint = hashlib.sha256(
            json.dumps(cmd, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        cancel = ""

        def commit(db: sqlite3.Connection) -> Data:
            now = self.store.clock.now()

            def apply() -> int:
                nonlocal cancel
                if "model" in cmd:
                    raise InvalidPage("整理页面使用服务配置的模型。")
                for source in attachments:
                    if source["type"] == "file":
                        files.attach(db, source)
                if key:
                    item = rec.get(db, key)
                    cancel = _change(db, item, cmd, attachments, now)
                else:
                    item = _new(db, cmd, attachments, now, sample, self.main)
                if key and cmd.get("action") == "aside":
                    version = rec.last(db, item, "page.aside")["version"]
                    return rec.event(db, item, "page.receipt", now, version=version)
                return rec.event(db, item, "page.receipt", now)

            return command(
                db,
                rec.SESSION,
                rid,
                {"project": key, "fingerprint": fingerprint},
                now,
                apply,
            )

        result = await self.store.transaction(commit)
        if cancel:
            # The transaction has already revoked this turn's write permission.
            # Cancellation is just an optimization for outstanding work.
            try:
                await self.runtime.cancel(cancel, "stop-" + uuid4().hex)
            except TurnClosed:
                pass
        self.runtime.wake()
        return result
