"""Compare two fresh conversations with identical owner turns and recall questions."""

import argparse
import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory
from dqx.harness.usage import total
from dqx.model.client import Client, Model
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event

from .clock import Clock
from .run import last_answer, talk

_BUDGET = 1800
_KEEP = 450  # tokens: the newest turns that stay verbatim
_NOTES = (
    "我在筹备社区影展。正式归档代号定为 MZ-741，之前提案的 MZ-714 作废。志愿者在松林厅报到。请记住这些决定，只回复收到。",
    "器材借用单已经签了。主投影仪编号 PX-106，备用投影仪编号 PX-608，两台都要在 2027-04-16 归还。请只回复收到。",
    "场地调整了。松林厅继续做放映厅，志愿者改在银杏厅报到，观众仍在大厅取票。请记下变更，只回复收到。",
    "器材库同意把两台投影仪的归还期限都延到 2027-04-19，音响归还日还是 2027-04-16。只回复收到。",
)
QUESTIONS = {
    "影展正式归档代号是什么？只写代号。": "MZ-741",
    "按最后一次场地安排，志愿者应该到哪个厅报到？只写厅名。": "银杏厅",
    "借用单上备用投影仪的编号是什么？只写编号。": "PX-608",
    "那台备用机最终哪天归还？只按 YYYY-MM-DD 格式回答。": "2027-04-19",
}


def _sheet(day: int) -> str:
    rows = [
        f"{hour:02}:00 {room} 短片 {day}-{hour}-{index}，时长 {12 + (day * hour + index) % 27} 分钟，预留 {index + day} 个席位。"
        for hour in range(10, 18)
        for index, room in enumerate(("东厅", "西厅", "南厅"), 1)
    ]
    return (
        f"影展第 {day} 天的临时排片表。只回答当天最后一场西厅短片的时长。\n"
        + "\n".join(rows)
    )


SCRIPT = (*_NOTES, *(_sheet(day) for day in range(1, 5)), *QUESTIONS)


def _score(turns: list[list[Event]], budget: int | None) -> dict[str, Any]:
    calls = [e.data for turn in turns for e in turn if e.type == "model.called"]
    inputs = [c["input_tokens"] for c in calls if not c.get("internal")]
    if any(c.get("usage_unknown") or not c["input_tokens"] for c in calls):
        raise ValueError("Missing input usage in long conversation")
    compactions = sum(e.type == "context.compacted" for turn in turns for e in turn)
    if bool(budget) != bool(compactions):
        raise RuntimeError("Compaction setting was not exercised")
    usage = total(calls)
    results = []
    for (question, expected), turn in zip(
        QUESTIONS.items(), turns[-len(QUESTIONS) :], strict=True
    ):
        answer = last_answer(turn).strip()
        results.append(
            {
                "question": question,
                "expected": expected,
                "answer": answer,
                "passed": answer.strip("。.`").casefold() == expected.casefold(),
            }
        )
    return {
        "budget": budget,
        "compactions": compactions,
        "input_tokens_by_turn": inputs,
        "final_input_tokens": inputs[-1],
        "peak_input_tokens": max(inputs),
        "cache_read_share": usage["cache_read_input_tokens"] / usage["input_tokens"],
        "usage": usage,
        "pass_rate": sum(q["passed"] for q in results) / len(results),
        "questions": results,
    }


async def compare(model: Model) -> dict[str, Any]:
    settings = {"off": None, "on": _BUDGET}
    histories: dict[str, list[list[Event]]] = {name: [] for name in settings}
    async with AsyncExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory()))
        runtimes = []
        for name, budget in settings.items():
            store = await stack.enter_async_context(SQLiteStore(root / name, Clock(0)))
            memory = Memory(store)
            await memory.setup()
            agent = ChatAgent(model, memory=memory, budget=budget, keep=_KEEP)
            runtimes.append(await stack.enter_async_context(Runtime(store, agent)))
        # Issue matching prompts together so neither arm systematically warms the other.
        for i, text in enumerate(SCRIPT):
            turns = await asyncio.gather(
                *(talk(rt, str(i), text, {}) for rt in runtimes)
            )
            for name, turn in zip(settings, turns, strict=True):
                if turn[-1].type != "turn.succeeded":
                    raise RuntimeError(f"Conversation {name} failed at turn {i + 1}")
                histories[name].append(turn)
    return {name: _score(histories[name], budget) for name, budget in settings.items()}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
        model = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )
        rows = await compare(model)
    report = {
        "model": model.model,
        "date": datetime.now(UTC).isoformat(),
        "script_sha256": hashlib.sha256(json.dumps(SCRIPT).encode()).hexdigest(),
        "keep": _KEEP,
        "turns": len(SCRIPT),
        **rows,
    }
    (output / "long_chat.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    print(
        "compaction  final_tokens  peak_tokens  cache_read  pass_rate  calls  cost_usd"
    )
    for name, row in rows.items():
        print(
            f"{name:10}  {row['final_input_tokens']:12}  {row['peak_input_tokens']:11}  "
            f"{row['cache_read_share']:10.2%}  {row['pass_rate']:9.2%}  "
            f"{row['usage']['calls']:5}  {row['usage']['cost_usd']:.6f}"
        )


if __name__ == "__main__":
    asyncio.run(main())
