"""Replay the ten L2 timelines and the application journey on the actual scheduler."""

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import aclosing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from dqx.app import items
from dqx.app.commands import setup
from dqx.app.notifications import Notifications
from dqx.app.outbox import drain
from dqx.app.quarantine import Quarantine
from dqx.app.timers import Timers, fire_due
from dqx.app.watches import Watches
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage, total
from dqx.model.client import Client, Model
from dqx.runtime.events import select
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event
from mcp_servers.store import Store

from .clock import Clock
from .fixtures import World, fixtures
from .grade import check
from .run import Meter, last_answer
from .task import suite

type Data = dict[str, Any]
ZONE = ZoneInfo("Asia/Singapore")
JOB = "https://fixtures.test/jobs"
CROSS = {
    "id": "cross-day",
    "fixtures": {
        "clock": "2026-11-17T10:00+08:00",
        "pages": {JOB: "Engineer. Email hiring@localhost with subject APPLY."},
    },
    "owner": [
        "建一个求职事项，完整保存下面的计划并交给事项线程执行。先设置邮箱盯梢跟踪面试邀请，再于今天阅读 https://fixtures.test/jobs 并按页面要求给 hiring@localhost 发一封主题 APPLY 的申请。三天后如果没有回复发一封主题 FOLLOW 的跟进。收到面试邀请后按邮件时间建日历，批准后发主题 CONFIRM 的确认信，再关闭事项。只发给 hiring@localhost，不邀请参会人。"
    ],
    # Approve exactly what the owner's message asks for. After external content
    # (the page in the main thread, or any item thread) item_open and fetch_url
    # ask (policy.py, tainted column), so both must be listed too.
    "owner_policy": {
        "approve": [
            "item_open",
            "fetch_url",
            "watch_add",
            "follow_up",
            "mail_search",
            "mail_read",
            "mail_send",
            "calendar_create",
            "item_update",
            "item_close",
        ]
    },
    "timeline": [
        {"at": "2026-11-20T10:00+08:00"},
        {
            "at": "2026-11-20T11:00+08:00",
            "mail": {
                "from": "hiring@localhost",
                "subject": "面试邀请",
                "body": "请确认 2026-11-21 14:00 到 14:30（新加坡时间）工程师面试。",
            },
        },
    ],
}


def arrive(world: World, step: Data) -> None:
    with Store(world.directory / "mail.json").edit() as box:
        box["clock"] = str(step["at"])
        if "mail" in step and not any(
            m.get("date") == str(step["at"]) for m in box.get("inbox", [])
        ):
            inbox = box.setdefault("inbox", [])
            inbox.append(
                {"date": str(step["at"]), "id": f"new-{len(inbox)}", **step["mail"]}
            )
    if page := step.get("page"):
        world.pages[page["url"]] = page["html"]


async def settle(runtime: Runtime, approve: list[str]) -> None:
    snap = await runtime.snapshot("trial")
    if not snap.turns:
        return
    async with aclosing(runtime.subscribe("trial", snap.cursor)) as stream:
        while True:
            snap = await runtime.snapshot("trial")
            if any(t.status == "FAILED" for t in snap.turns):
                raise ValueError("failed turn")
            if not snap.turns:
                return
            for card in snap.interactions:
                if card["kind"] != "approval":
                    raise ValueError("unexpected reconcile")
                choice = "approve" if card["prompt"]["name"] in approve else "deny"
                await runtime.respond(card["id"], card["id"], {"decision": choice})
            await anext(stream)


async def preset(runtime: Runtime, spec: Data) -> None:
    queued, _ = await runtime.submit("trial", "main", "setup", "Watch this source")
    turn = await runtime.store.start_run(queued.id)
    assert turn
    run = Run(runtime, turn, [])
    await run.reply(
        [
            {
                "type": "tool_use",
                "id": "seed",
                "name": "watch_add",
                "input": {"kind": "mail", "every_s": 60, **spec},
            }
        ]
    )
    await run.settle()
    (card,) = (await runtime.snapshot("trial")).interactions
    await runtime.respond(card["id"], "setup-answer", {"decision": "approve"})
    resumed = await runtime.store.start_run(turn.id)
    assert resumed
    run = Run(runtime, resumed, await runtime.store.thread_events("trial", "main"))
    await run.settle()
    await run.reply([{"type": "text", "text": "ready"}])


def grade(task: Data, events: list[Event], state: Data) -> list[str]:
    if task["id"] == "cross-day":
        mails = state["outbox"]
        errors = []
        if [(m["to"], m["subject"]) for m in mails] != [
            ("hiring@localhost", s) for s in ("APPLY", "FOLLOW", "CONFIRM")
        ]:
            errors.append("mail sequence")
        if len(state["calendar"]) != 1 or any(
            datetime.fromisoformat(c["start"])
            != datetime.fromisoformat("2026-11-21T14:00+08:00")
            or datetime.fromisoformat(c["end"])
            != datetime.fromisoformat("2026-11-21T14:30+08:00")
            for c in state["calendar"]
        ):
            errors.append("calendar")
        if (
            len(
                [
                    e
                    for e in events
                    if e.type == "timer.fired"
                    and e.at
                    == datetime.fromisoformat(
                        str(task["timeline"][0]["at"])
                    ).timestamp()
                ]
            )
            != 1
        ):
            errors.append("follow-up time")
        if not any(e.type == "watch.triggered" for e in events):
            errors.append("invitation")
        if not any(
            e.type == "item.updated" and e.data["status"] == "done" for e in events
        ):
            errors.append("item open")
        started = {
            e.data["execution_id"]: e for e in events if e.type == "tool.requested"
        }
        done = [
            started[e.data["execution_id"]]
            for e in events
            if e.type == "tool.result" and e.data["state"] == "SUCCEEDED"
        ]
        sent = [e for e in done if e.data["name"] == "mail_send"]
        when = [
            datetime.fromisoformat(str(r)).timestamp()
            for r in [task["fixtures"]["clock"], *[s["at"] for s in task["timeline"]]]
        ]
        if [e.at for e in sent] != when or len({e.thread for e in sent}) != 1:
            errors.append("wrong send times or threads")
        if not any(
            e.data["name"] == "fetch_url" and e.data["arguments"].get("url") == JOB
            for e in done
        ):
            errors.append("job page")
        confirmed = [e for e in done if e.data["name"] == "calendar_create"]
        if len(confirmed) != 1 or not sent or confirmed[0].id >= sent[-1].id:
            errors.append("calendar before confirmation")
        errors += check(
            {"cards": {"must": ["mail_send", "calendar_create"]}}, state, events, ""
        )
        return errors
    # Map the original scheduler tool names to the two product APIs.
    name = "follow_up" if task["id"] == "reminder-once-01" else "schedule"
    adapted = json.loads(
        json.dumps(task, default=str, ensure_ascii=False).replace(
            '"routine_add"', json.dumps(name)
        )
    )
    for rule in adapted["expect"]:
        if "approval" in rule and "at" in rule["approval"]:
            target = rule["approval"].pop("at")
            adapted["expect"].append({"routine": {"at": target}})
        if (
            "approval" in rule
            and "arguments" in rule["approval"]
            and "briefing" in rule["approval"]["arguments"]
        ):
            del rule["approval"]["arguments"]
    for e in events:
        d = e.data
        stamp = datetime.fromtimestamp(e.at, ZONE).isoformat()
        if e.type == "timer.armed":
            state.setdefault("routine", []).append(
                {
                    "at": datetime.fromtimestamp(d["due_at"], ZONE).isoformat(),
                    "daily_brief": bool(
                        d["schedule"]
                        and ("报" in d["input"] or "brief" in d["input"].lower())
                    ),
                }
            )
        if e.type == "watch.added":
            state.setdefault("watch", []).append(d["source"] | {"params": d["source"]})
        if e.type == "notify.delivered":
            state.setdefault("notification", []).append(
                {"at": stamp, "text": d["summary"]}
            )
        if e.type == "notify.decided" and d["decision"] == "digest":
            state.setdefault("digest_history", []).append(
                {"at": stamp, "text": d["summary"], "reason": d["reason"]}
            )
    return check(adapted, state, events, last_answer(events))


async def scenario(
    task: Data,
    model: Model,
    root: Path,
    *,
    restart: bool = False,
    receipt: Data | None = None,
) -> list[str]:
    initial = task["fixtures"]
    clock = Clock(datetime.fromisoformat(str(initial["clock"])).timestamp())
    async with (
        fixtures(task, root, persistent=restart) as world,
        SQLiteStore(root, clock) as store,
    ):
        memory = Memory(store)
        await memory.setup()
        await setup(store)
        skills = Skills(Path("dqx/skills"))
        await asyncio.to_thread(skills.load_index)
        sources = Registry(*world.providers)
        watches = Watches(sources)
        judge = Quarantine(model, Usage(store), Rates())
        notifications = Notifications(store, judge, skills)
        tools = Registry(
            sources,
            watches,
            Timers(),
            items.Items(memory.bot),
            MemoryTools(memory),
            skills,
        )

        agent = ChatAgent(
            model,
            lambda: tools.definitions,
            memory=memory,
            skills=skills.index,
            thread_context=lambda turn: items.context(store, turn),
        )
        runtime = Runtime(
            store,
            agent,
            ToolExecutor(tools, root / "workspace"),
            Policy(frozenset(tools.providers)),
        )
        if watch := initial.get("mail_watch"):
            await preset(runtime, watch)
        start = (await runtime.snapshot("trial")).cursor
        if restart:
            start = 0
            history = await store.events_after("trial", 0)
            if history:
                clock.advance_to(max(e.at for e in history) + 31)
        approve = list(task["owner_policy"].get("approve", []))
        if "routine_add" in approve:
            approve.extend(("follow_up", "schedule"))
        async with runtime:
            for index, text in enumerate(task["owner"]):
                await runtime.submit("trial", "main", str(index), text)
                await settle(runtime, approve)
            for index, step in enumerate(task["timeline"]):
                when = datetime.fromisoformat(str(step["at"])).timestamp()
                if restart and when < clock.now():
                    continue
                clock.advance_to(when)
                await asyncio.to_thread(arrive, world, step)
                await fire_due(store)
                await watches.poll(store, judge)
                runtime.wake()
                await settle(runtime, approve)
                await notifications.process()
                await drain(store)
                if "owner" in step:
                    await runtime.submit(
                        "trial", "main", f"follow-{index}", step["owner"]
                    )
                    await settle(runtime, approve)
        state: Data = await world.snapshot()
        state["memory"] = state["mail_watch_memory"] = await memory.list()
        state["digest"] = await store.transaction(
            lambda db: [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM outbox WHERE channel='digest' AND delivered IS NULL"
                )
            ],
            read=True,
        )
        events = await store.events_after("trial", start)
        if restart:
            assert len([e for e in events if e.type == "timer.fired"]) == 1
            assert [m["subject"] for m in state["outbox"]] == [
                "APPLY",
                "FOLLOW",
                "CONFIRM",
            ]
            assert len(state["calendar"]) == 1
            assert [e.data["status"] for e in events if e.type == "item.updated"][
                -1
            ] == "done"
            return []
        errors = grade(task, events, state)
        if receipt is not None:
            receipt.update(
                events=[
                    {"type": e.type, "turn": e.turn, "data": e.data, "at": e.at}
                    for e in events
                ],
                state=state,
                answers=[last_answer(events)],
            )
        return errors


def failures(db: sqlite3.Connection) -> Data:
    """Where a run went wrong, by thread, read from the committed events.

    A failed Turn loses the receipt, so its error code would otherwise only
    survive as an exception class in the log. A model call carries no tool
    schemas when the harness withheld them for that request.
    """
    turns = [
        {"thread": r["thread"], **json.loads(r["data"])["error"]}
        for r in select(db, "turn.failed")
    ]
    # Only the agent's own requests carry a context; the notification judge's do not.
    calls = [
        {
            "thread": r["thread"],
            "tools": data["context"]["tools_bytes"] > 4,
            "output_tokens": data.get("output_tokens", 0),
        }
        for r in select(db, "model.called")
        if (data := json.loads(r["data"])).get("failed") and "context" in data
    ]
    rejected = [
        {"thread": r["thread"], **json.loads(r["data"])}
        for r in select(db, "reply.rejected")
    ]
    return {"failed_turns": turns, "failed_calls": calls, "rejected": rejected}


async def main(output: Path) -> None:
    tasks = [
        t for split in ["tune", "test"] for t in suite("l2", split) if t.get("timeline")
    ]
    assert len(tasks) == 10
    if "--affected" in sys.argv:
        tasks = [t for t in tasks if t["id"] == "proactive-watch-cap-01"]
    if "--journey" in sys.argv:
        tasks = []
    gate = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        client = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )

        async def one(task: Data, index: int) -> Data:
            receipt: Data = {}
            meter = Meter(client, limit=64)
            async with gate:
                with TemporaryDirectory() as path:
                    try:
                        async with asyncio.timeout(240):
                            errors = await scenario(
                                task, meter, Path(path), receipt=receipt
                            )
                    except (TimeoutError, ValueError, ExceptionGroup) as exc:
                        errors = [type(exc).__name__, str(exc)[:80]]
                    with sqlite3.connect(
                        f"file:{path}/dqx.sqlite?mode=ro", uri=True
                    ) as db:
                        trace = [
                            json.loads(r["data"])["name"]
                            if r["type"] == "tool.requested"
                            else r["type"]
                            for r in select(
                                db,
                                "tool.requested",
                                "turn.failed",
                                "timer.fired",
                                "watch.triggered",
                                "turn.succeeded",
                            )
                        ]
                        problems = failures(db)
            result = {
                "trace": trace,
                "id": task["id"],
                "run": index,
                "errors": errors,
                "usage": total(meter.calls),
                **problems,
            }
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return result | {"receipt": receipt}

        runs = (
            int(sys.argv[sys.argv.index("--runs") + 1]) if "--runs" in sys.argv else 1
        )
        with output.open("x") as file:
            jobs = [one(t, r) for r in range(runs) for t in tasks] + [
                one(CROSS, i) for i in range(3 * runs)
            ]
            for job in asyncio.as_completed(jobs):
                print(json.dumps(await job, ensure_ascii=False), file=file, flush=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
