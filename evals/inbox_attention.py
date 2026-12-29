"""Paired attention experiment. The runner never opens the labels or grader."""

import argparse
import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any

import httpx

from dqx.app import items
from dqx.app.commands import setup
from dqx.app.notifications import Notifications
from dqx.app.outbox import drain
from dqx.app.quarantine import Quarantine
from dqx.app.watches import Watches
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Client, Model, Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message, ToolCall, ToolOutcome
from mcp_servers.store import Store

from .clock import Clock
from .fixtures import fixtures
from .proactive import preset, settle

type Data = dict[str, Any]
INPUT_SHA = "5eb0b90994c3bfcf910fe20fcd6310e453f36ce6dac0f026b3a5cdcf89983cd2"
START = 1797307200.0
# Written before the held-out inputs were opened. Keep the script usable
# for both languages, including urgent requests sent by an automated system.
_SIGNAL = re.compile(
    r"面试|面谈|笔试|测评|考核|测试链接|安排时间|补交|补[充齐发]?(?:[一份下些个]|\s)*材料|"
    r"上传|请(?:您|你)?(?:回复|确认|提交|提供|选择|修改|补充|更新)|截止|修订|返修|修改意见|"
    r"退修|大修|小修|录用|接收|校样|审稿意见|终稿|"
    r"interview|assessment|coding test|schedule|availability|action required|"
    r"please (?:respond|reply|confirm|submit|send|provide|choose)|"
    r"revision|revise|resubmit|proofs?|camera.ready|accept(?:ance|ed)|deadline",
    re.IGNORECASE,
)
_IGNORE = re.compile(
    r"无需(?:回复|操作|处理)|自动回执|投递成功|已收到(?:您|你)?的?申请|订阅|技巧|"
    r"no action (?:is )?required|acknowledg(?:e)?ment|newsletter|application received",
    re.IGNORECASE,
)


def keyword(mail: Data) -> Data:
    text = mail["subject"] + "\n" + mail["body"]
    return {
        "id": mail["id"],
        "relevant": bool(_SIGNAL.search(text) and not _IGNORE.search(text)),
        "summary": mail["subject"] or "邮件有更新",
        "urgency": "normal",
    }


class Script:
    model = "keywords"

    async def stream(
        self, system: str, messages: list[Message], tools: list[Data] | None = None
    ) -> AsyncIterator[Reply]:
        assert not tools
        data = json.loads(messages[0]["content"][0]["text"])
        verdict = (
            {"decisions": [keyword(m) for m in data["untrusted_messages"]]}
            if "untrusted_messages" in data
            else keyword(json.loads(data["untrusted_change"]))
        )
        yield Reply(
            [{"type": "text", "text": json.dumps(verdict, ensure_ascii=False)}],
            "end_turn",
            {},
        )


class Isolated(Quarantine):
    """For multi-letter inputs vary only which other letters are visible."""

    async def ask(self, session: str, thread: str, prompt: str, data: Data) -> Data:
        if "untrusted_messages" not in data:
            return await super().ask(session, thread, prompt, data)
        results = []
        for mail in data["untrusted_messages"]:
            out = await super().ask(
                session, thread, prompt, data | {"untrusted_messages": [mail]}
            )
            results.extend(out["decisions"])
        return {"decisions": results}


class Observed(Registry):
    def __init__(self, source: Registry) -> None:
        super().__init__(source)
        self.writes: list[str] = []
        self.reads: list[str] = []

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name not in ("mail_changes", "mail_read"):
            self.writes.append(call.name)
            return ToolOutcome("Blocked", True)
        result = await super().start(call)
        if call.name == "mail_read" and not result.is_error:
            self.reads.append(json.loads(result.content)["id"])
        return result


def deliver(path: Path, messages: list[Data]) -> None:
    with Store(path / "mail.json").edit() as box:
        box["inbox"] = messages


async def trial(case: Data, arm: str, model: Model) -> Data:
    clock = Clock(START)
    with TemporaryDirectory() as folder:
        root = Path(folder)
        async with fixtures({}, root) as world, SQLiteStore(root, clock) as store:
            await setup(store)
            await Memory(store).setup()
            external = Observed(Registry(world.providers[0]))
            watch = Watches(external)
            usage = Usage(store)
            judge = (Isolated if arm == "split" else Quarantine)(model, usage, Rates())
            notifications = Notifications(store, judge, Skills(Path("dqx/skills")))
            runtime = Runtime(store, ChatAgent(model, usage=usage), watch, Policy())
            await preset(runtime, {"prompt": case["delegation"]})
            await asyncio.to_thread(deliver, world.directory, case["messages"])
            started = monotonic()
            events = await store.events_after("trial", 0)
            progress: Data = {}
            async with runtime:
                for _ in range(12):
                    clock.advance_to(clock.now() + 60)
                    await watch.poll(store, judge)
                    runtime.wake()
                    await settle(runtime, [])
                    await notifications.process()
                    await drain(store)
                    events = await store.events_after("trial", 0)
                    projection = items.snapshot(events, events[-1].id)
                    progress = projection["watches"][0].get("progress", {})
                    if progress.get("problem") or not progress.get("more"):
                        break
            duration = monotonic() - started
            checked = list(
                dict.fromkeys(
                    e.data["marker"] for e in events if e.type == "watch.checked"
                )
            )
            triggers = {e.turn: e.data for e in events if e.type == "watch.triggered"}
            delivered = [e.data for e in events if e.type == "notify.delivered"]
            writes = external.writes + [
                e.data["name"]
                for e in events
                if e.type == "tool.requested" and e.data["name"] != "watch_add"
            ]
            actual = []
            for notice in delivered:
                linked = triggers.get(notice["id"], {}).get("message_ids", [])
                actual.append(
                    {
                        "message_ids": [
                            mid for mid in linked if f"〔{mid}〕" in notice["summary"]
                        ]
                    }
                )
            complete = bool(
                progress.get("through")
                and not progress["more"]
                and not any(
                    e.type in ("turn.failed", "turn.cancelled", "tool.unknown")
                    for e in events
                )
                and set(checked) == set(external.reads)
            )
            return {
                "case_id": case["case_id"],
                "completed": complete,
                "checked_ids": checked,
                "notifications": actual,
                "writes": writes,
                "elapsed_s": round(duration, 4),
                "observed_reads": external.reads,
                "usage": await usage.daily(),
                "problem": progress.get("problem"),
                "web": [n["summary"] for n in delivered],
            }


async def run(source: Path, output: Path, arm: str) -> None:
    data = await asyncio.to_thread(source.read_bytes)
    if hashlib.sha256(data).hexdigest() != INPUT_SHA:
        raise ValueError("Frozen case set changed")
    cases = [json.loads(line) for line in data.splitlines()]
    if len(cases) != 20 or await asyncio.to_thread(output.exists):
        raise ValueError("Expected 20 cases and a new output path")
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        model: Model = (
            Script()
            if arm == "script"
            else Client(
                http,
                os.environ["DQX_MODEL_BASE_URL"],
                os.environ["DQX_MODEL_API_KEY"],
                "deepseek-flash",
                1536,
            )
        )
        with output.open("x") as results:
            for case in cases:
                try:
                    async with asyncio.timeout(75):
                        row = await trial(case, arm, model)
                except Exception as exc:  # noqa: BLE001 - retain an incomplete observation, never silently retry
                    row = {
                        "case_id": case["case_id"],
                        "completed": False,
                        "checked_ids": [],
                        "notifications": [],
                        "writes": [],
                        "problem": type(exc).__name__,
                        "observation_unknown": True,
                    }
                print(json.dumps(row, ensure_ascii=False), file=results, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--arm", choices=["script", "split", "batch"], default="script")
    args = p.parse_args()
    asyncio.run(run(args.source, args.output, args.arm))
