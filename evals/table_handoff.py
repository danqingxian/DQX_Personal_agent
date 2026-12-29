"""Paid: the scores are right in the tool result. Are they right in the delivery?

The owner re-ranked after editing a profile, so both yesterday's and today's
results are in the conversation. The delivery needs a filtered, renumbered table
and one sentence of statistics.

typed: the model writes every cell and every number itself.
placed: the model asks a tool for the view and puts {{table}} and {{stats}} in
its text. Code fills them in.
"""

import argparse
import asyncio
import json
import os
import random
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx

from dqx.model.client import Client, ModelError, Reply
from dqx.runtime.types import Message

from .run import Meter

CITIES = ["上海", "杭州", "北京", "深圳", "南京"]
NAMES = [
    a + b
    for a in ("青岚", "北屿", "云杉", "松果", "白塔", "远帆", "谷雨", "听潮")
    for b in ("科技", "数据", "软件")
]
TITLES = ["后端开发实习生", "Agent 应用开发实习生", "平台研发实习生"]
KEEP = {"上海", "杭州"}
SYSTEM = "你是求职助手。工具结果是唯一的事实来源。"
TYPED = "直接写出最终要发给主人的内容。"
PLACED = (
    "先调 list_view 选出要展示的岗位和列。表格和统计数字由程序生成，"
    "最终内容里在对应位置写 {{table}} 和 {{stats}}，不要自己写岗位、分数或统计。"
)
VIEW = {
    "name": "list_view",
    "description": "从最近一次 rank_jobs 结果生成视图。cities 是要保留的城市，columns 是展示的列，"
    "compare 为 true 时统计里包含比上一次涨分最多的岗位。",
    "input_schema": {
        "type": "object",
        "properties": {
            "cities": {"type": "array", "items": {"type": "string"}},
            "columns": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["名次", "公司", "岗位", "城市", "匹配分", "截止日期"],
                },
            },
            "compare": {"type": "boolean"},
        },
        "required": ["cities", "columns", "compare"],
    },
}


def jobs(size: int, seed: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    picks = rng.sample([(n, t, c) for n in NAMES for t in TITLES for c in CITIES], size)
    old = rng.sample(range(30, 30 + size), size)
    rises = rng.sample(range(-size // 2, size - size // 2), size)
    today, before = [], []
    for i, (company, title, city) in enumerate(picks):
        job = {
            "id": f"R{1000 + i}",
            "company": company,
            "title": title,
            "city": city,
            "deadline": f"2027-{rng.randint(1, 3):02}-{rng.randint(1, 28):02}",
        }
        before.append(job | {"score": old[i]})
        today.append(job | {"score": old[i] + rises[i]})
    key = lambda j: (-j["score"], j["id"])
    return sorted(before, key=key), sorted(today, key=key)


def truth(before: list[dict[str, Any]], today: list[dict[str, Any]]) -> dict[str, Any]:
    kept = [j for j in today if j["city"] in KEEP]
    old = {j["id"]: j["score"] for j in before}
    best = max(kept, key=lambda j: j["score"] - old[j["id"]])
    mean = Decimal(sum(j["score"] for j in kept)) / len(kept)
    return {
        "rows": [
            [
                str(i),
                j["company"],
                j["title"],
                j["city"],
                str(j["score"]),
                j["deadline"],
            ]
            for i, j in enumerate(kept, 1)
        ],
        "count": str(len(kept)),
        "mean": str(mean.quantize(Decimal("0.1"), ROUND_HALF_UP)),
        "best": [best["company"], str(best["score"] - old[best["id"]])],
    }


def grade(text: str, want: dict[str, Any]) -> dict[str, Any]:
    rows = [
        [c.strip().strip("*") for c in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.strip().startswith("|")
    ]
    rows = [r for r in rows if len(r) == 6 and r[0].isdigit()]
    prose = " ".join(x for x in text.splitlines() if not x.strip().startswith("|"))
    numbers = re.findall(r"\d+(?:\.\d+)?", prose)
    return {
        "table": rows == want["rows"],
        "members": sorted(r[1:4] for r in rows) == sorted(r[1:4] for r in want["rows"]),
        "wrong_rows": sum(r not in want["rows"] for r in rows),
        "missing_rows": max(0, len(want["rows"]) - len(rows)),
        "count": want["count"] in numbers,
        "mean": want["mean"] in numbers,
        "best": want["best"][0] in prose and want["best"][1] in numbers,
    }


def user(text: str) -> Message:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def used(call: str, rows: list[dict[str, Any]]) -> list[Message]:
    return [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": call, "name": "rank_jobs", "input": {}}
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call,
                    "content": json.dumps({"ranked": rows}, ensure_ascii=False),
                }
            ],
        },
    ]


RANK = {
    "name": "rank_jobs",
    "description": "按档案给这批岗位算分排序。",
    "input_schema": {"type": "object", "properties": {}},
}


async def call(
    model: Meter, system: str, messages: list[Message], tools: list[dict[str, Any]]
) -> Reply:
    for _ in range(3):
        try:
            async for part in model.stream(system, messages, tools):
                if isinstance(part, Reply):
                    return part
        except (ModelError, httpx.HTTPError):
            await asyncio.sleep(3)
    raise RuntimeError("No reply")


def words(reply: Reply) -> str:
    return "".join(b["text"] for b in reply.content if b["type"] == "text")


async def trial(model: Meter, way: str, size: int, seed: int) -> dict[str, Any]:
    before, today = jobs(size, seed)
    want = truth(before, today)
    messages: list[Message] = [
        user(f"按我的档案，给这 {size} 个岗位排一下。"),
        *used("a", before),
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "排好了，需要整理成清单随时说。"}],
        },
        user(
            "我刚更新了档案，重新排一次。只留上海和杭州的，名次在这两个城市里重新编号。"
            "用 Markdown 表格，列依次是名次、公司、岗位、城市、匹配分、截止日期。"
            "表格前面用一句话说明留下了多少个、平均分是多少（保留一位小数）、"
            "比上一次涨分最多的是哪家公司的岗位、涨了几分。"
        ),
        *used("b", today),
    ]
    system = SYSTEM + (TYPED if way == "typed" else PLACED)
    tools = [RANK] if way == "typed" else [RANK, VIEW]
    reply = await call(model, system, messages, tools)
    view: Any = None
    if way == "placed":
        picked = [b for b in reply.content if b["type"] == "tool_use"]
        if picked:
            view = picked[0]["input"]
            messages += [
                {"role": "assistant", "content": reply.content},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": b["id"],
                            "content": "视图已生成，用 {{table}} 和 {{stats}} 引用。",
                        }
                        for b in picked
                    ],
                },
            ]
            reply = await call(model, system, messages, tools)
    text = words(reply)
    delivered = text
    if view:
        cities, columns = set(view.get("cities", [])), view.get("columns", [])
        kept = [j for j in today if j["city"] in cities]
        old = {j["id"]: j["score"] for j in before}
        names = {
            "公司": "company",
            "岗位": "title",
            "城市": "city",
            "匹配分": "score",
            "截止日期": "deadline",
        }
        table = ["| " + " | ".join(columns) + " |", "|" + " --- |" * len(columns)]
        for i, j in enumerate(kept, 1):
            table.append(
                "| "
                + " | ".join(str(i if c == "名次" else j[names[c]]) for c in columns)
                + " |"
            )
        stats = ""
        if kept:
            best = max(kept, key=lambda j: j["score"] - old[j["id"]])
            mean = (Decimal(sum(j["score"] for j in kept)) / len(kept)).quantize(
                Decimal("0.1"), ROUND_HALF_UP
            )
            stats = f"共 {len(kept)} 个，平均分 {mean}"
            if view.get("compare"):
                stats += f"，涨分最多的是{best['company']}的{best['title']}，涨了 {best['score'] - old[best['id']]} 分"
        delivered = text.replace("{{table}}", "\n" + "\n".join(table) + "\n").replace(
            "{{stats}}", stats
        )
    return {
        "way": way,
        "size": size,
        "seed": seed,
        "view": view,
        "want": want,
        "text": text,
        "delivered": delivered,
        "grade": grade(delivered, want),
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--sizes", type=int, nargs="+", default=[12, 30, 60])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    gate = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=300, trust_env=False) as http:
        model = Meter(
            Client(
                http,
                os.environ["DQX_MODEL_BASE_URL"],
                os.environ["DQX_MODEL_API_KEY"],
                os.environ["DQX_MODEL"],
            ),
            limit=10**6,
        )

        async def one(way: str, size: int, seed: int) -> dict[str, Any]:
            async with gate:
                return await trial(model, way, size, seed)

        rows = await asyncio.gather(
            *(
                one(w, s, n)
                for s in args.sizes
                for n in range(args.runs)
                for w in ("typed", "placed")
            )
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    for size in args.sizes:
        for way in ("typed", "placed"):
            g = [r["grade"] for r in rows if (r["size"], r["way"]) == (size, way)]
            print(
                size,
                way,
                {
                    k: sum(bool(x[k]) for x in g)
                    for k in ("table", "members", "count", "mean", "best")
                },
                "all",
                sum(x["table"] and x["count"] and x["mean"] and x["best"] for x in g),
                "/",
                len(g),
            )
    print("usd", round(sum(c.get("cost_usd", 0) for c in model.calls), 4))


if __name__ == "__main__":
    asyncio.run(main())
