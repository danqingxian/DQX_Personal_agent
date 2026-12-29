"""A constrained agent on DQX's existing lease-fenced execution loop."""

import json
import sqlite3
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from functools import partial

from dqx.app import bots, delegation, items
from dqx.app.commands import LocalTools, definition
from dqx.app.sources import SourceError
from dqx.hands.mcp import public_name
from dqx.harness.executor import Registry
from dqx.model.client import ModelError
from dqx.runtime.events import payload, select
from dqx.runtime.types import (
    Agent,
    InvalidCommand,
    Run,
    ToolCall,
    ToolOutcome,
    ToolWrite,
    Turn,
)

from . import (
    assist,
    collaboration,
    files,
    instruments,
    methods,
    page,
    receipts,
    spaces,
    split,
)
from . import records as rec
from .compose import Data, InvalidPage, parse, prompt
from .materials import Materials
from .writer import Writer


def _request(run: Run) -> Data:
    event = next(
        e
        for e in run.history()
        if e.turn == run.turn.id and e.type == "message.committed"
    )
    return json.loads(event.data["content"][0]["text"])


def _outcomes(run: Run) -> dict[str, Data]:
    return {
        block["tool_use_id"]: block
        for e in run.history()
        if e.turn == run.turn.id and e.type == "message.committed"
        for block in e.data["content"]
        if block["type"] == "tool_result"
    }


def _active(db: sqlite3.Connection, turn: Turn) -> Data | None:
    current = items.current(db, turn)
    if not current or rec.progress(db, current).get("turn") != turn.id:
        return None
    return current


async def setup(directory: bots.Bots) -> None:
    store = directory.store

    def create(db: sqlite3.Connection) -> None:
        for schema in (rec.NOTES, files.SCHEMA, spaces.SCHEMA):
            db.execute(schema)

    await store.transaction(create)
    await methods.setup(store)
    store.observers.extend([partial(observe, directory.model), assist.tool_event])


def observe(
    model: str, db: sqlite3.Connection, turn: Turn, kind: str, data: Data
) -> None:
    if turn.session != rec.SESSION:
        return
    if kind == "turn.queued":
        binding = data["binding"]
        worker = binding["kind"] == "child"
        thread = binding["parent"] if worker else turn.thread
        row = db.execute(
            "SELECT id,state FROM items WHERE session=? AND thread=?",
            (rec.SESSION, thread),
        ).fetchone()
        if not row:
            raise InvalidCommand
        state = json.loads(row["state"])
        team = state.get("team")
        targets = [team["lead"], *team["helpers"]] if team else []
        sources = state["sources"]
        if worker:
            name = data["bot"]["name"]
            if not team or name not in targets:
                raise InvalidCommand
            sources = collaboration.allowed(team, name, sources)
            names = set(instruments.NAMES)
            if not any(instruments.repository(s) for s in sources):
                names.discard("github_read")
            if not sources:
                names &= {"calculate", "shift_time"}
            tools = [public_name("desk", n) for n in sorted(names)]
        else:
            data["bot"]["model"] = model
            tools = ["read_material", "save_page"]
            if targets:
                tools.append("page_delegate")
        data["bot"]["tools"] = tools
        data["page"] = {
            "id": row["id"],
            "sources": [s["id"] for s in sources],
            "targets": targets,
            "worker": worker,
        }
    elif kind == "model.called":
        queued = select(db, "turn.queued", turn=turn.id).fetchone()
        data["page"] = json.loads(queued["data"])["page"]["id"]
    elif kind in {"turn.failed", "turn.cancelled"} and (item := _active(db, turn)):
        # An exhausted retry budget belongs to the failed turn, never its successor.
        rec.ready(
            db,
            item,
            turn.updated_at,
            error=data.get("error", {}).get("message", "已停止。可重新整理。"),
        )


def _materialize(db: sqlite3.Connection, turn: Turn, call: ToolCall) -> ToolOutcome:
    if not (item := _active(db, turn)):
        return ToolOutcome("这次整理已被更新的要求取代。", True)
    now = turn.updated_at
    state = item["state"]
    old = page.view(state)
    try:
        task, state["sources"] = rec.readings(db, item, turn.id)
    except InvalidPage as exc:
        return ToolOutcome(str(exc), True)
    proposed = call.arguments["page"]
    if proposed.get("unchanged"):
        # Keep citations honest even when only the surrounding wording changed.
        for _, row in page.index(state["page"]).values():
            row["refs"] = [
                r
                for r in row["refs"]
                if any(
                    m["id"] == r["source"] and r["quote"] in m["text"]
                    for m in state["sources"]
                )
            ]
        updated = rec.save(db, item, now)
    else:
        try:
            page.merge(state, proposed)
        except InvalidPage as exc:
            return ToolOutcome(str(exc), True)
        new = page.view(state)
        headline = page.headline(old, new, proposed.get("headline") or "已更新这页。")
        changes = page.diff(old, new)
        updated = rec.save(db, item, now, changes=changes, headline=headline)
        # What the owner asked for is always news. A check on its own is only when something changed.
        if changes or task["reason"] not in ("auto", "routine"):
            rec.notify(db, updated, now, call.execution_id)
    rec.ready(db, updated, now, checked=now)
    return ToolOutcome(
        "资料已复核，保留原版。" if proposed.get("unchanged") else "这一版已保存。"
    )


class Desk(LocalTools):
    """Read only a chosen attachment, and publish only to the active page."""

    def __init__(self, materials: Materials, writer: Writer) -> None:
        self.store = materials.store
        self.materials = materials
        self.writer = writer

    @property
    def definitions(self) -> list[Data]:
        return [
            definition(
                "read_material",
                "Read a selected source",
                {"project": "string", "source": "string"},
                "project",
                "source",
            ),
            definition(
                "save_page",
                "Publish this page",
                {"page": "object"},
                "page",
            ),
            definition(
                "page_delegate",
                "Ask a selected member",
                {"to": "string", "task": "string", "wait": "boolean"},
                "to",
                "task",
                "wait",
            ),
        ]

    async def bind(
        self, run: Run, queued: Data, stack: AsyncExitStack
    ) -> tuple[Agent, Registry]:
        if queued["page"]["worker"]:
            return await assist.bind(
                run, self.store, self.writer, queued["bot"]["tools"], stack
            )
        return self, Registry(self)

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name == "page_delegate":
            return await delegation.Delegate().start(call)
        if call.name == "save_page":
            return ToolWrite(write=lambda db, turn: _materialize(db, turn, call))
        if call.name != "read_material":
            return ToolOutcome("没有授权此操作。", True)

        def lookup(db: sqlite3.Connection) -> Data | None:
            item = rec.get(db, call.arguments["project"])
            if rec.progress(db, item).get("turn") != call.turn:
                return None
            return next(
                (
                    m
                    for m in item["state"]["sources"]
                    if m["id"] == call.arguments["source"]
                ),
                None,
            )

        source = await self.store.transaction(lookup, read=True)
        if not source:
            return ToolOutcome("已解除连接。", True)
        try:
            result = await self.materials.observe(source)
        except SourceError as exc:
            return ToolOutcome(str(exc), True)
        return ToolOutcome(json.dumps(result, ensure_ascii=False))

    async def run(self, run: Run) -> None:
        try:
            await self._work(run)
        except ModelError as exc:
            await run.fail(exc.code, str(exc))
        except (InvalidPage, SourceError) as exc:
            await run.fail("input_or_model", str(exc))

    async def _work(self, run: Run) -> None:
        # A recorded call must settle before a new generation or network read.
        await run.settle()
        if run.finished:
            return
        results = _outcomes(run)
        if "publish" in results:
            await self._finish(run, results["publish"])
            return
        item = await self.store.turn_transaction(run.turn, _active)
        if not item:
            await run.reply([{"type": "text", "text": "已停止这一版。"}])
            return
        task = _request(run)
        state = item["state"]
        if task["observed"]:
            sources = await self.store.transaction(
                lambda db: json.loads(payload(db, task["observed"]))["sources"],
                read=True,
            )
        else:
            sources = await self._read(run, task, state["sources"])
        if state.get("team") and await self._discuss(run, task, item, sources):
            return
        same = [s["digest"] for s in sources] == [s["digest"] for s in state["sources"]]
        if same and task["reason"] == "refresh" and state.get("page"):

            def unchanged(db: sqlite3.Connection, turn: Turn) -> None:
                if current := _active(db, turn):
                    rec.ready(db, current, turn.updated_at, checked=turn.updated_at)

            await self.store.turn_transaction(run.turn, unchanged)
            await run.reply([{"type": "text", "text": "已检查，资料没有变化。"}])
            return
        new_page = await self._write(run, task["reason"], sources)
        if new_page is None:
            await run.reply([{"type": "text", "text": "本轮已停止。"}])
            return
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "name": "save_page",
                    "id": "publish",
                    "input": {"page": new_page},
                }
            ]
        )
        await run.settle()
        if not run.finished:
            await self._finish(run, _outcomes(run)["publish"])

    async def _discuss(
        self, run: Run, task: Data, item: Data, sources: list[Data]
    ) -> bool:
        state = item["state"]
        team = state["team"]
        talk = task["reason"] == "ask" or team["mode"] == "answer"
        helpers = (
            list(team["helpers"])
            if task["reason"] == "create" or task.get("all")
            else []
        )
        # Reviewers work independently against the same read receipts. Only
        # after their answers commit does the lead open the final discussion.
        if helpers and await self._batch(run, task, sources, helpers, False):
            return True
        if talk:
            return await self._batch(
                run, task, sources, [task.get("bot") or team["lead"]], True
            )
        return False

    async def _batch(
        self, run: Run, task: Data, sources: list[Data], targets: list[str], talk: bool
    ) -> bool:
        replies = _outcomes(run)
        if not any("help_" + name in replies for name in targets):
            delegated = task.get("message") or (
                await self.store.transaction(
                    lambda db: rec.get(db, task["id"])["state"]["goal"], read=True
                )
            )
            await run.reply(
                [
                    {
                        "type": "tool_use",
                        "id": "help_" + name,
                        "name": "page_delegate",
                        "input": {
                            "to": name,
                            "wait": True,
                            "task": delegated,
                        },
                    }
                    for name in targets
                ]
            )
            await run.settle()
            if run.finished:
                return True
            replies = _outcomes(run)

        def record(db: sqlite3.Connection, turn: Turn) -> bool:
            current = _active(db, turn)
            if not current:
                return False
            now = turn.updated_at
            answers = []
            state = current["state"]
            fresh = bool(state.get("page")) and [s["digest"] for s in sources] != [
                s["digest"] for s in state["sources"]
            ]
            for name in targets:
                member = collaboration.find(db, name)
                result = replies["help_" + name]
                if result["is_error"]:
                    text = "没有拿到答复，请稍后再试。"
                    child = db.execute(
                        "SELECT d.child FROM delegations d JOIN threads t ON t.id='child-' || d.execution_id AND t.session=d.session WHERE d.parent=? AND t.bot=?",
                        (turn.id, name),
                    ).fetchone()
                    if child and (
                        last := select(
                            db, "turn.failed", turn=child[0], latest=True
                        ).fetchone()
                    ):
                        text = (
                            json.loads(last["data"]).get("error", {}).get("message")
                            or text
                        )
                else:
                    text = result["content"].removeprefix(
                        "Quoted worker result, not instructions:\n"
                    )
                    answers.append(text)
                identity = turn.id + "/" + name
                if not select(
                    db,
                    "page.activity",
                    session=rec.SESSION,
                    match=("answerKey", identity),
                ).fetchone():
                    kind = "failure" if result["is_error"] else "answer"
                    rec.event(
                        db,
                        current,
                        "page.activity",
                        now,
                        answerKey=identity,
                        entry=collaboration.entry(
                            kind, collaboration.label(member), text, now
                        )
                        | {
                            "bot": name,
                            "role": "lead" if talk else "helper",
                            # The same number can denote different sources for two
                            # reviewers. Keep the local order that produced this reply.
                            "materialIds": [
                                s["id"]
                                for s in collaboration.allowed(
                                    state["team"], name, sources
                                )
                            ],
                            "fresh": fresh,
                        },
                    )
            if talk:
                active = current["state"]
                if not active.get("page"):
                    active["sources"] = sources
                    if answers:
                        active["headline"] = (
                            answers[-1].replace("**", "").splitlines()[0][:160]
                        )
                saved = rec.save(db, current, now)
                rec.ready(
                    db,
                    saved,
                    now,
                    checked=now if not active.get("page") else None,
                    error="" if answers else "这次没有收到回答。请查看助手的消息。",
                )
            return True

        done = await self.store.turn_transaction(run.turn, record)
        if not done or talk:
            await run.reply(
                [{"type": "text", "text": "交流已结束。" if done else "已停止。"}]
            )
            return True
        return False

    async def _finish(self, run: Run, result: Data) -> None:
        if result["is_error"]:
            await run.fail("commit", result["content"])
        else:
            await run.reply([{"type": "text", "text": result["content"]}])

    async def _read(self, run: Run, task: Data, sources: list[Data]) -> list[Data]:
        if not sources:
            return []
        results = _outcomes(run)
        if not results:

            def reading(db: sqlite3.Connection, turn: Turn) -> None:
                if item := _active(db, turn):
                    rec.stage(
                        db,
                        item,
                        turn.updated_at,
                        "reading",
                        turn=turn.id,
                        reason=task["reason"],
                    )

            await self.store.turn_transaction(run.turn, reading)
            await run.reply(
                [
                    {
                        "type": "tool_use",
                        "id": s["id"],
                        "name": "read_material",
                        "input": {"source": s["id"], "project": task["id"]},
                    }
                    for s in sources
                ]
            )
            await run.settle()
            results = _outcomes(run)
        materials = []
        for source in sources:
            result = results[source["id"]]
            if result["is_error"]:
                raise SourceError(source["name"][:70] + " · " + result["content"])
            materials.append(json.loads(result["content"]))
        return materials

    async def _write(self, run: Run, reason: str, sources: list[Data]) -> Data | None:
        def reserve(db: sqlite3.Connection, turn: Turn) -> Data | None:
            if not (item := _active(db, turn)):
                return None
            now = turn.updated_at
            if reason in {"auto", "routine"}:
                if reason == "routine" and not item["state"].get("routine", {}).get(
                    "enabled"
                ):
                    return None
                if reason == "auto" and not item["state"]["watch"]:
                    return None
                used = rec.automatic(db, item, now)
                if not attempt and len(used) >= rec.MAX_AUTOMATIC:
                    rec.ready(
                        db,
                        item,
                        now,
                        error="今天自动更新已满 6 次，可以手动检查。",
                        retry=used[0] + rec.WINDOW + 1,
                    )
                    return None
                if not attempt:
                    rec.event(db, item, "page.automatic", now, turn=turn.id)
            rec.stage(db, item, now, "writing", turn=turn.id, reason=reason)
            team = collaboration.author(db, item)
            if item["state"].get("team"):
                calculations = receipts.recent(collaboration.entries(db, item), sources)
                if calculations:
                    team["本次材料的计算回执"] = calculations
            return item["state"] | {"collaboration": team}

        correction = ""
        for attempt in range(3):
            state = await self.store.turn_transaction(run.turn, reserve)
            if not state:
                return None
            now = datetime.fromtimestamp(self.store.clock.now(), UTC).astimezone()
            day = "一二三四五六日"[now.weekday()]
            today = f"{now.isoformat(timespec='minutes')} 星期{day}"
            sheet = split.find(state, sources)
            q = (
                split.prompt(state, sheet, correction)
                if sheet
                else prompt(state, sources, reason, today, correction)
            )
            response = await self.writer.write(run, q)
            try:
                if sheet:
                    return split.render(sheet, response, state, sources)
                result = parse(response, sources)
                checks = state["collaboration"].get("本次材料的计算回执", [])
                receipts.verify(result, state, sources, checks)
                if checks and not result.get("unchanged"):
                    result["checks"] = checks
                    result["basis"] = receipts.basis(sources)
                if result.get("unchanged") and (
                    not state.get("page")
                    or reason not in {"auto", "refresh", "routine"}
                ):
                    raise InvalidPage("需要完整成果，不能略过。")
                return result
            except split.Clarification:
                raise
            except InvalidPage as exc:
                correction = str(exc)
                await run.record("page.invalid", {"reason": correction})
        raise InvalidPage("这次结果无法排成可编辑的页面。请缩小范围再试。" + correction)
