"""Compare paired job-preparation tasks on the product runtime and delegation gate."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, TextIO

import httpx

from dqx.app import delegation
from dqx.app.bots import Bots
from dqx.app.main import SystemClock, Team
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.usage import total
from dqx.model.client import Client
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore

from .run import Meter

CASES = [
    ("OrchidRail", "SignalPad", "列车调度", "Python", "缩短调度延迟", "37%"),
    ("CopperSeed", "LakeBell", "田间灌溉", "Rust", "减少传感器丢包", "23%"),
    ("LinenCloud", "PageFinch", "电子档案", "Kotlin", "提升索引速度", "41%"),
    ("WaveMaple", "SoundFern", "音乐教育", "Swift", "降低音频卡顿率", "28%"),
    ("KiteAmber", "MoonCrate", "仓储物流", "Go", "降低分拣误差", "19%"),
]
type Data = dict[str, Any]


async def trial(
    root: Path, case: tuple[str, ...], teamwork: bool, http: httpx.AsyncClient
) -> Data:
    org, product, area, language, achievement, number = case
    (root / "job.txt").write_text(
        f"{org} 的产品 {product} 服务于{area}。招聘熟悉 {language} 的工程师。"
    )
    task = f"用 read_file 读取 job.txt 研究公司。我的履历是用 {language} {achievement} {number}。请在最终回复分别写公司与产品分析、匹配岗位的一条简历、两道相关面试问题。原样保留公司名、产品名、技术和数字，每题用问号。不要虚构经历。"
    if teamwork:
        task += "你负责公司研究。读完后用两次 delegate 把资料分别交给 writer 定制简历和 coach 设计两题，均 wait=true，等待两份结果再整合。"
    model = os.environ["DQX_MODEL"]
    client = Meter(
        Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            model,
        )
    )
    async with SQLiteStore(root, SystemClock()) as store:
        await Memory(store, "lead").setup()
        bots = Bots(store, "lead")
        await bots.setup(
            model, ["read_file", "delegate"] if teamwork else ["read_file"]
        )
        await delegation.setup(store)
        if teamwork:
            for name, persona in [
                ("writer", "只根据给定材料写一条准确的简历。"),
                ("coach", "根据岗位重点设计两个面试问题。"),
            ]:
                await bots.change(
                    "POST",
                    name,
                    name,
                    {
                        "name": name,
                        "persona": persona,
                        "tools": [],
                        "memory": name,
                        "model": model,
                        "hosts": [],
                    },
                )
        tools = Registry(Tools(http, root), delegation.Delegate())

        def build(queued: Data) -> tuple[ChatAgent, Registry]:
            bot = queued["bot"]
            return ChatAgent(
                client,
                lambda: [d for d in tools.definitions if d["name"] in bot["tools"]],
                system=bot["persona"],
                memory=Memory(store, bot["name"]),
            ), tools

        team = Team(store, build)
        start = perf_counter()
        async with (
            asyncio.timeout(200),
            Runtime(store, team, team, Policy()) as runtime,
        ):
            parent, _ = await runtime.submit("s", "main", "start", task)
            while (snap := await store.snapshot("s")).turns:
                for card in snap.interactions:
                    if card["kind"] == "approval":
                        approve = card["prompt"]["name"] == "delegate"
                        await runtime.respond(
                            card["id"],
                            card["id"],
                            {"decision": "approve" if approve else "deny"},
                        )
                if await delegation.drain(store):
                    runtime.wake()
                await asyncio.sleep(0.05)
            seconds = perf_counter() - start
        events = await store.events_after("s", 0)
        final = next(
            (
                e
                for e in reversed(events)
                if e.turn == parent.id
                and e.type == "message.committed"
                and e.data["role"] == "assistant"
            ),
            None,
        )
        answer = (
            "".join(b["text"] for b in final.data["content"] if b["type"] == "text")
            if final
            else ""
        )
        reads = {
            e.data["execution_id"]
            for e in events
            if e.type == "tool.requested" and e.data["name"] == "read_file"
        }
        workers = [e.data["to"] for e in events if e.type == "delegation.started"]
        checks = {
            "success": any(
                e.turn == parent.id and e.type == "turn.succeeded" for e in events
            ),
            "research": any(
                e.type == "tool.result"
                and e.data["execution_id"] in reads
                and e.data["state"] == "SUCCEEDED"
                for e in events
            )
            and all(s in answer for s in (org, product, area)),
            "resume": language in answer and number in answer,
            "questions": len(re.findall("[？?]", answer)) >= 2,
            "workers": not teamwork
            or (
                sorted(workers) == ["coach", "writer"]
                and sum(e.type == "turn.succeeded" for e in events) == 3
            ),
        }
        main = total(
            e.data for e in events if e.type == "model.called" and e.turn == parent.id
        )
        usage = total(client.calls)
        return {
            "task": org,
            "mode": "multi" if teamwork else "single",
            "passed": all(checks.values()),
            "checks": checks,
            "answer": answer,
            "main": main["input_tokens"] + main["output_tokens"],
            "total": usage["input_tokens"] + usage["output_tokens"],
            "seconds": round(seconds, 2),
            "usage": usage,
        }


async def main(output: TextIO) -> None:
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        for i, case in enumerate(CASES):
            for multi in (bool(i % 2), not bool(i % 2)):
                with TemporaryDirectory() as folder:
                    result = await trial(Path(folder), case, multi, http)
                    print(
                        json.dumps(result, ensure_ascii=False),
                        file=output,
                        flush=True,
                    )
                    print(
                        result["task"],
                        result["mode"],
                        result["checks"],
                        result["seconds"],
                        flush=True,
                    )


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x") as stream:
        asyncio.run(main(stream))
