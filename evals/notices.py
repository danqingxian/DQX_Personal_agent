"""Thirty simulated days of notices, to see what arrives in time and what only disturbs.

    python -m evals.notices [--json OUT] [--seeds N]

The real pipeline runs on a simulated clock: a watch reports, DQX decides, the
outbox delivers, the owner reacts. No model is called. The two places that need
one are replaced by fixed behaviour that is the same for every version measured:
the watch already read when each message stops being useful, and the judge for
undecided notices says now to most of them. So the numbers compare rules, not models,
and the invented month is not a forecast of anybody's inbox.

Copied into the evals folder of a checkout from before act_by existed, the same
file measures that one: it ignores the field.
"""

import argparse
import asyncio
import json
import random
import sqlite3
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

from dqx.app import outbox
from dqx.app.commands import setup
from dqx.app.feedback import react
from dqx.app.notifications import Notifications
from dqx.app.quarantine import Quarantine
from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.events import append, select
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore, enqueue
from evals.clock import Clock

type Data = dict[str, Any]

ZONE = ZoneInfo("Asia/Singapore")
START = datetime(2027, 1, 4, tzinfo=ZONE)
DAYS = 30
HOUR = 3600
# What the owner needs to still do something about it.
ROOM = HOUR / 2

# name, messages a day, hours it stays useful, whether the owner wants it at all
SOURCES: list[tuple[str, float, tuple[float, float] | None, bool]] = [
    ("面试邀请", 0.5, (2, 20), True),
    ("日程变更", 0.5, (1, 12), True),
    ("缴费通知", 0.3, (72, 240), True),
    ("打折信息", 3, None, False),
    ("新闻摘要", 2, None, False),
    ("论坛回复", 2, None, False),
]


@dataclass
class Message:
    at: float
    source: str
    act_by: float | None
    wanted: bool
    turn: str = ""


def month(seed: int) -> list[Message]:
    rng = random.Random(seed)
    out = []
    for source, daily, useful, wanted in SOURCES:
        for _ in range(round(daily * DAYS)):
            at = START.timestamp() + rng.random() * DAYS * 24 * HOUR
            act_by = at + rng.uniform(*useful) * HOUR if useful else None
            out.append(Message(at, source, act_by, wanted))
    return sorted(out, key=lambda m: m.at)


class Judge:
    """Says now to nine wanted notices in ten and to six unwanted ones in ten."""

    model = "judge"

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)

    async def stream(
        self,
        system: str,
        messages: list[Data],
        tools: list[Data] | None = None,
    ) -> AsyncIterator[str | Reply]:
        asked = json.loads(messages[0]["content"][0]["text"])
        if "notices" in asked:
            answer: Data = {"order": list(range(len(asked["notices"])))}
        else:
            wanted = {name for name, _, _, w in SOURCES if w}
            share = 0.9 if asked["candidate"]["summary"] in wanted else 0.6
            now = self.rng.random() < share
            answer = {"decision": "now" if now else "digest", "reason": "judge"}
        text = json.dumps(answer, ensure_ascii=False)
        yield Reply([{"type": "text", "text": text}], "end_turn", {})


async def report(store: SQLiteStore, message: Message, number: int) -> None:
    """A watch's Turn, finished: what the notification pipeline picks up."""

    def add(db: sqlite3.Connection) -> str:
        turn, _ = enqueue(
            db, "main", f"w{number}", f"w{number}", "x", message.at, origin="watch"
        )
        data: dict[str, Any] = {
            "id": message.source,
            "item": f"none-{message.source}",
            "summary": message.source,
            "urgency": "normal",
            "source": "watch:" + message.source,
        }
        if message.act_by:
            data["act_by"] = message.act_by
        append(db, turn, "watch.triggered", data)
        return turn.id

    message.turn = await store.transaction(add)
    turn = await store.start_run(message.turn)
    assert turn
    history = await store.thread_events("main", turn.thread)
    run = Run(Runtime(store, ChatAgent(Judge(0))), turn, history)
    await run.reply([{"type": "text", "text": "ok"}])


async def live(seed: int) -> Data:
    messages = month(seed)
    clock = Clock(START.timestamp())
    with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        async with SQLiteStore(Path(folder), clock) as store:
            memory = Memory(store)
            await memory.setup()
            await setup(store)
            skills = Skills(Path(outbox.__file__).parents[1] / "skills")
            await asyncio.to_thread(skills.load_index)
            judge = Quarantine(Judge(seed), Usage(store), Rates())
            notices = Notifications(store, judge, skills)
            owner = random.Random(seed + 1)
            answers: list[tuple[float, str, str]] = []
            seen: set[str] = set()
            by_turn = {}
            coming = list(enumerate(messages))
            end = START.timestamp() + (DAYS + 1) * 24 * HOUR
            while clock.time < end:
                while coming and coming[0][1].at <= clock.time:
                    number, message = coming.pop(0)
                    await report(store, message, number)
                    by_turn[message.turn] = message
                await notices.process()
                await outbox.drain(store)
                for key, at in await delivered(store, "web"):
                    if key in seen:
                        continue
                    seen.add(key)
                    wanted = by_turn[key].wanted
                    # Most notices get no answer, and none at night.
                    if owner.random() < 0.6:
                        when = awake(at + 600)
                        answers.append(
                            (when, key, "useful" if wanted else "not_useful")
                        )
                answers.sort()
                while answers and answers[0][0] <= clock.time:
                    _, key, reaction = answers.pop(0)
                    await react(memory, key, "r-" + key, reaction)
                times = [a[0] for a in answers[:1]] + [m.at for _, m in coming[:1]]
                times += await waiting(store)
                later = [t for t in times if t > clock.time]
                clock.time = min(later, default=end)
            web = dict(await delivered(store, "web"))
            brief = dict(await delivered(store, "digest"))
    return measure(messages, web, brief)


def awake(at: float) -> float:
    local = datetime.fromtimestamp(at, ZONE)
    if 8 <= local.hour < 23:
        return at
    morning = local.replace(hour=8, minute=30, second=0, microsecond=0)
    if local.hour >= 23:
        morning += timedelta(days=1)
    return morning.timestamp()


async def delivered(store: SQLiteStore, channel: str) -> list[tuple[str, float]]:
    def read(db: sqlite3.Connection) -> list[tuple[str, float]]:
        at = {row["id"]: row["at"] for row in select(db, "notify.delivered")}
        rows = db.execute(
            "SELECT id,delivered FROM outbox WHERE channel=? AND delivered IS NOT NULL",
            (channel,),
        )
        return [(key, at[event]) for key, event in rows if event in at]

    return await store.transaction(read, read=True)


async def waiting(store: SQLiteStore) -> list[float]:
    rows = await store.transaction(
        lambda db: db.execute(
            "SELECT DISTINCT due FROM outbox WHERE delivered IS NULL"
        ).fetchall(),
        read=True,
    )
    return [due for (due,) in rows]


def measure(
    messages: list[Message], web: dict[str, float], brief: dict[str, float]
) -> Data:
    timed = [m for m in messages if m.act_by and m.act_by - m.at < 48 * HOUR]
    reached = {m.turn: web.get(m.turn, brief.get(m.turn, float("inf"))) for m in timed}
    night = [
        t for t in web.values() if not 8 <= datetime.fromtimestamp(t, ZONE).hour < 23
    ]
    unwanted = {m.turn for m in messages if not m.wanted}
    return {
        "timed": len(timed),
        "in_time": sum(reached[m.turn] <= (m.act_by or 0) - ROOM for m in timed),
        "missed": sum(reached[m.turn] >= (m.act_by or 0) for m in timed),
        "interruptions": len(web),
        "unwanted": len(unwanted & web.keys()),
        "at_night": len(night),
    }


async def main(out: Path | None, seeds: int) -> None:
    months = await asyncio.gather(*(live(seed) for seed in range(seeds)))
    total = {k: sum(m[k] for m in months) for k in months[0]}
    days = DAYS * seeds
    result = {
        "months": seeds,
        "有时限的消息": total["timed"],
        "来得及处理": round(total["in_time"] / total["timed"], 3),
        "过期才知道": round(total["missed"] / total["timed"], 3),
        "每天打扰次数": round(total["interruptions"] / days, 2),
        "每天没用的打扰": round(total["unwanted"] / days, 2),
        "每月夜里打扰": round(total["at_night"] / seeds, 2),
    }
    for name, value in result.items():
        print(f"{name}\t{value}")
    if out:
        text = json.dumps(result | {"by_month": months}, ensure_ascii=False, indent=2)
        await asyncio.to_thread(out.write_text, text + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--seeds", type=int, default=4)
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    options = parser.parse_args()
    asyncio.run(main(options.json, options.seeds))
