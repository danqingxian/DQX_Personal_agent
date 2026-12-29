"""Paid: the same job pages read by one agent in parallel, or by one helper each.

facts: every page is independent. slots: the choices must fit together.
A copied arm gives each helper the parent's whole conversation.
"""

import argparse
import asyncio
import json
import os
import random
import re
import statistics
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from dqx.model.client import Client, ModelError, Reply

from .run import Meter

type Data = dict[str, Any]
NAMES = [
    "星河",
    "青竹",
    "远山",
    "蓝鲸",
    "松果",
    "流萤",
    "北斗",
    "云帆",
    "白鹭",
    "晨曦",
    "石榴",
    "沧海",
    "银杏",
    "飞鸟",
    "长风",
    "明镜",
    "落霞",
    "春泥",
    "寒山",
    "听雨",
    "玉兰",
    "归舟",
    "千帆",
    "半夏",
]
NOISE = [
    "我们是一支年轻而专注的团队，成员来自不同的专业背景，重视代码质量，也重视彼此的成长。",
    "团队负责的系统每天处理大量请求，你会接触到缓存、消息队列、数据库优化等真实的工程问题。",
    "我们提供弹性的工作时间、免费的下午茶和健身房，以及每季度一次的团队活动。",
    "导师会带着你从一个小需求开始，逐步参与方案评审、开发、测试和上线的完整过程。",
    "公司鼓励内部分享，每周五下午有技术沙龙，往期主题包括检索系统、可观测性和编译原理。",
    "表现优秀的同学有机会获得转正名额，转正流程包括述职和部门评审。",
    "我们希望你对新技术保持好奇，遇到问题愿意先自己查资料，再带着思路来讨论。",
    "往届实习生参与过推荐、风控和内部工具等方向，有的同学把项目写进了毕业设计。",
]
HISTORY = "".join(f"第{i}天的聊天：{NOISE[i % 8]}" for i in range(120))


def build(
    rng: random.Random, count: int, length: int = 60
) -> tuple[dict[str, str], Data]:
    pages, truth = {}, {}
    for name in rng.sample(NAMES, count):
        months, days, day = (
            rng.choice([3, 4, 6]),
            rng.choice([3, 4, 5]),
            rng.randint(18, 25),
        )
        extended = rng.random() < 0.4
        year = rng.choice(["2026", "2027", "2027", "2028"])
        starts = sorted(rng.sample(range(9, 17), 3))
        lines = [rng.choice(NOISE) for _ in range(length)]
        facts = [
            f"本岗位面向 {year} 届毕业生。",
            f"往年一般要求实习两个月，今年起要求连续实习不少于 {months} 个月。",
            f"每周到岗 {days} 天。",
            f"投递截止 12 月 {day} 日。",
            f"首轮面试可选周三 {'、'.join(f'{h}:00' for h in starts)}，每场一小时。",
        ]
        if extended:
            facts.append(
                f"更新：因报名踊跃，投递截止延长到 12 月 {day + 5} 日，以此为准。"
            )
        for fact, at in zip(
            facts, sorted(rng.sample(range(5, length - 2), len(facts))), strict=True
        ):
            lines[at] += fact
        pages[name] = f"{name} 后端开发实习生\n" + "\n".join(lines)
        truth[name] = {
            "year": year,
            "months": months,
            "days": days,
            "deadline": f"12-{day + 5 * extended:02d}",
            "slots": starts,
        }
    return pages, truth


FACTS = (
    "读完下面每一家的岗位页面：{names}。每家给出毕业届别 year（字符串）、最短实习月数 months、"
    "每周到岗天数 days、最终投递截止日 deadline（格式 12-05）。"
    '最后只输出 JSON：{{"公司名":{{"year":"2027","months":3,"days":4,"deadline":"12-20"}}}}，一家都不能少。'
)
SLOTS = (
    "我要在周三把这几家的首轮面试都排上：{names}。先读每家页面上的可选时间，每家选一个开始时间，"
    '两场不能是同一个钟点。最后只输出 JSON：{{"公司名":9}}，数字是几点，一家都不能少。'
)


def tool(name: str, description: str, *keys: str) -> Data:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {k: {"type": "string"} for k in keys},
            "required": list(keys),
        },
    }


READ = tool("read_page", "读取一家公司的完整岗位页面，可以一次调用多个", "company")
SPLIT = tool(
    "delegate",
    "交给一个独立的子助手，它看不到这段对话，只返回一段结果。可以一次交出多个",
    "company",
    "task",
)


class Desk:
    def __init__(self, client: Client, pages: dict[str, str], arm: str) -> None:
        self.model = Meter(client, limit=10**6)
        self.pages, self.arm, self.helpers = pages, arm, 0

    async def ask(self, system: str, messages: list[Any], tools: list[Data]) -> Reply:
        for _ in range(4):
            try:
                async for part in self.model.stream(system, messages, tools):
                    if isinstance(part, Reply):
                        return part
            except (ModelError, httpx.HTTPError):
                await asyncio.sleep(3)
        raise RuntimeError("No reply")

    async def loop(self, system: str, task: str, tools: list[Data]) -> str:
        messages: list[Any] = [
            {"role": "user", "content": [{"type": "text", "text": task}]}
        ]
        for _ in range(30):
            reply = await self.ask(system, messages, tools)
            messages.append({"role": "assistant", "content": reply.content})
            calls = [b for b in reply.content if b["type"] == "tool_use"]
            if not calls:
                return "".join(b["text"] for b in reply.content if b["type"] == "text")
            results = await asyncio.gather(*(self.use(c) for c in calls))
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": c["id"], "content": r}
                        for c, r in zip(calls, results, strict=True)
                    ],
                }
            )
        return ""

    async def use(self, call: Data) -> str:
        company = str(call["input"].get("company", ""))
        if call["name"] == "read_page":
            return self.pages.get(company, "没有这家公司")
        self.helpers += 1
        system = "你是子助手，只完成交给你的这一件事，简短地返回结果。"
        if self.arm == "copied":
            system += "\n主助手的完整对话如下。\n" + HISTORY
        return await self.loop(
            system, f"公司：{company}\n任务：{call['input'].get('task', '')}", [READ]
        )


def grade(kind: str, answer: str, truth: Data) -> Data:
    try:
        match = re.search(r"\{.*\}", answer, re.DOTALL)
        data = json.loads(match[0]) if match else {}
    except ValueError:
        data = {}
    if kind == "facts":
        fields = ("year", "months", "days", "deadline")
        right = sum(
            str((data.get(n) or {}).get(f)) == str(t[f])
            for n, t in truth.items()
            for f in fields
        )
        return {
            "right": right,
            "of": len(truth) * 4,
            "perfect": right == len(truth) * 4,
        }
    offered = all(data.get(n) in t["slots"] for n, t in truth.items())
    clash = len(data) - len(set(data.values()))
    return {"offered": offered, "clashes": clash, "perfect": offered and not clash}


async def trial(
    http: httpx.AsyncClient, kind: str, arm: str, count: int, length: int, run: int
) -> Data:
    e = os.environ
    client = Client(
        http, e["DQX_MODEL_BASE_URL"], e["DQX_MODEL_API_KEY"], e["DQX_MODEL"], 8192
    )
    seed = run * 1000
    pages, truth = build(random.Random(seed), count, length)
    while kind == "slots" and not feasible([t["slots"] for t in truth.values()]):
        seed += 1
        pages, truth = build(random.Random(seed), count, length)
    desk = Desk(client, pages, arm)
    system = "你是求职助手。" + (
        "每家公司交给一个子助手去读，一次全部交出去，再汇总它们的结果。"
        if arm != "one"
        else "一次把所有页面都读回来，再回答。"
    )
    if arm == "copied":
        system += "\n" + HISTORY
    started = monotonic()
    task = (FACTS if kind == "facts" else SLOTS).format(names="、".join(pages))
    answer = await desk.loop(system, task, [READ] if arm == "one" else [SPLIT])
    return {
        "kind": kind,
        "arm": arm,
        "count": count,
        "length": length,
        "lead": desk.model.calls[-1]["input_tokens"],
        "run": run,
        "seconds": round(monotonic() - started, 1),
        "helpers": desk.helpers,
        "calls": len(desk.model.calls),
        "input": sum(c["input_tokens"] for c in desk.model.calls),
        "output": sum(c["output_tokens"] for c in desk.model.calls),
        "usd": sum(c.get("cost_usd", 0) for c in desk.model.calls),
        "answer": answer,
        "truth": truth,
        **grade(kind, answer, truth),
    }


def feasible(slots: list[list[int]]) -> bool:
    def place(i: int, used: frozenset[int]) -> bool:
        return i == len(slots) or any(
            h not in used and place(i + 1, used | {h}) for h in slots[i]
        )

    return place(0, frozenset())


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument(
        "--plan", nargs="+", required=True, help="kind:arm:companies:lines"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    gate = asyncio.Semaphore(3)
    async with httpx.AsyncClient(timeout=300, trust_env=False) as http:

        async def one(plan: str, run: int) -> Data:
            kind, arm, count, length = plan.split(":")
            async with gate:
                return await trial(http, kind, arm, int(count), int(length), run)

        rows = await asyncio.gather(
            *(one(p, r) for r in range(args.runs) for p in args.plan)
        )
    args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    for plan in args.plan:
        kind, arm, count, length = plan.split(":")
        g = [
            r
            for r in rows
            if (r["kind"], r["arm"], r["count"], r["length"])
            == (kind, arm, int(count), int(length))
        ]
        mid = {
            k: round(statistics.median(r[k] for r in g), 4)
            for k in ("seconds", "helpers", "calls", "lead", "input", "output", "usd")
        }
        print(
            plan,
            "perfect",
            sum(r["perfect"] for r in g),
            "/",
            len(g),
            "fields",
            f"{sum(r.get('right', 0) for r in g)}/{sum(r.get('of', 0) for r in g)}",
            "clashes",
            sum(r.get("clashes", 0) for r in g),
            mid,
        )


if __name__ == "__main__":
    asyncio.run(main())
