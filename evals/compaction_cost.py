"""Paid: from what length does compaction pay for itself?

The owner notes and recall questions of long_chat, with as many daily sheets
between them as asked; four days is long_chat's own script. Each arm's system
prompt carries its own nonce, so neither starts from the other's provider
cache, or from an earlier run's. With --cold the nonce changes every turn, as
if the cache had expired since the owner last wrote. Every model call is kept
with its turn and stage, so both arms can be compared at every length.
"""

import argparse
import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from itertools import accumulate
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import httpx

from dqx.harness.agent import ChatAgent
from dqx.harness.context import SYSTEM
from dqx.harness.memory import Memory
from dqx.harness.usage import total
from dqx.model.client import Client, Model
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event

from .clock import Clock
from .long_chat import _BUDGET, _KEEP, _NOTES, QUESTIONS, _sheet
from .run import last_answer, talk

_COUNTERS = ("input_tokens", "cache_read_input_tokens", "output_tokens", "cost_usd")
_STAGES = ("reply", "flush", "checkpoint")


def script(days: int) -> tuple[str, ...]:
    return (*_NOTES, *(_sheet(day) for day in range(1, days + 1)), *QUESTIONS)


def _stage(event: Event) -> str | None:
    """The fold stage that the internal calls before this event belong to."""
    if event.type == "memory.flushed":
        return "flush"
    if event.type == "context.compacted":
        return "checkpoint"
    if event.type == "context.compaction_failed":
        return "flush" if event.data["stage"] == "flush" else "checkpoint"
    return None


def calls(turns: list[list[Event]]) -> list[dict[str, Any]]:
    """Every model call with its turn and stage: reply, flush or checkpoint."""
    rows: list[dict[str, Any]] = []
    for number, turn in enumerate(turns, 1):
        pending: list[dict[str, Any]] = []
        for event in turn:
            if event.type == "model.called":
                row = {"turn": number, "stage": "reply"}
                row |= {key: event.data[key] for key in _COUNTERS}
                row["unknown"] = event.data.get("usage_unknown", False)
                if event.data.get("internal"):
                    pending.append(row)
                rows.append(row)
            elif stage := _stage(event):
                for row in pending:
                    row["stage"] = stage
                pending = []
        if pending:
            raise ValueError(f"An internal call in turn {number} belongs to no fold")
    return rows


def score(turns: list[list[Event]]) -> dict[str, Any]:
    """long_chat's measures, except that a call whose usage never arrived is
    counted, not fatal: a long run meets the odd dropped stream."""
    data = [e.data for turn in turns for e in turn if e.type == "model.called"]
    sizes = [
        next(
            e.data["input_tokens"]
            for e in reversed(turn)
            if e.type == "model.called"
            and not e.data.get("internal")
            and not e.data.get("failed")
        )
        for turn in turns
    ]
    usage = total(data)
    results = []
    for (question, expected), turn in zip(
        QUESTIONS.items(), turns[-len(QUESTIONS) :], strict=True
    ):
        answer = last_answer(turn).strip()
        passed = answer.strip("。.`").casefold() == expected.casefold()
        results.append({"question": question, "answer": answer, "passed": passed})
    return {
        "compactions": sum(e.type == "context.compacted" for t in turns for e in t),
        "input_tokens_by_turn": sizes,
        "final_input_tokens": sizes[-1],
        "peak_input_tokens": max(sizes),
        "cache_read_share": usage["cache_read_input_tokens"] / usage["input_tokens"],
        "usage": usage,
        "unknown_usage_calls": sum(bool(c.get("usage_unknown")) for c in data),
        "pass_rate": sum(q["passed"] for q in results) / len(results),
        "questions": results,
    }


def stages(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Calls and counters summed by stage."""
    result = {}
    for stage in _STAGES:
        mine = [row for row in rows if row["stage"] == stage]
        result[stage] = {"calls": len(mine)} | {
            key: round(sum(row[key] for row in mine), 12) for key in _COUNTERS
        }
    return result


def spent(rows: list[dict[str, Any]], turns: int) -> list[float]:
    """Estimated dollars spent by the end of each turn."""
    per_turn = [0.0] * turns
    for row in rows:
        per_turn[row["turn"] - 1] += row["cost_usd"]
    return [round(value, 12) for value in accumulate(per_turn)]


def crossover(off: list[float], on: list[float]) -> int | None:
    """The first length from which compacting has cost no more, to the end."""
    first = None
    for turn, (a, b) in enumerate(zip(off, on, strict=True), 1):
        if b > a:
            first = None
        elif first is None:
            first = turn
    return first


async def compare(
    model: Model, days: int, cold: bool, budget: int, keep: int
) -> dict[str, Any]:
    lines = script(days)
    settings = {"off": None, "on": budget}
    histories: dict[str, list[list[Event]]] = {name: [] for name in settings}
    async with AsyncExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory()))
        agents = []
        runtimes = []
        for name, value in settings.items():
            store = await stack.enter_async_context(SQLiteStore(root / name, Clock(0)))
            memory = Memory(store)
            await memory.setup()
            agent = ChatAgent(model, memory=memory, budget=value, keep=keep)
            agents.append(agent)
            runtimes.append(await stack.enter_async_context(Runtime(store, agent)))
        for i, text in enumerate(lines):
            if cold or not i:
                for agent in agents:
                    agent.system = f"{SYSTEM} Conversation {uuid4().hex}."
            turns = await asyncio.gather(
                *(talk(rt, str(i), text, {}) for rt in runtimes)
            )
            for name, turn in zip(settings, turns, strict=True):
                if turn[-1].type != "turn.succeeded":
                    raise RuntimeError(f"Conversation {name} failed at turn {i + 1}")
                histories[name].append(turn)
    report: dict[str, Any] = {}
    for name in settings:
        rows = calls(histories[name])
        report[name] = score(histories[name]) | {
            "stages": stages(rows),
            "spent_usd_by_turn": spent(rows, len(lines)),
            "calls": rows,
        }
    report["crossover_turn"] = crossover(
        report["off"]["spent_usd_by_turn"], report["on"]["spent_usd_by_turn"]
    )
    return report


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--days", type=int, default=4)
    parser.add_argument("--cold", action="store_true")
    # long_chat's small threshold by default; the product's is 32000 and 8000.
    parser.add_argument("--budget", type=int, default=_BUDGET)
    parser.add_argument("--keep", type=int, default=_KEEP)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    lines = script(args.days)
    async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
        model = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )
        rows = await compare(model, args.days, args.cold, args.budget, args.keep)
    report = {
        "model": model.model,
        "date": datetime.now(UTC).isoformat(),
        "script_sha256": hashlib.sha256(json.dumps(lines).encode()).hexdigest(),
        "days": args.days,
        "cold": args.cold,
        "budget": args.budget,
        "keep": args.keep,
        "turns": len(lines),
        **rows,
    }
    (args.output / "compaction_cost.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    print(
        "compaction  final_tokens  peak_tokens  cache_read  pass_rate  folds  calls  unknown  cost_usd"
    )
    for name in ("off", "on"):
        row = report[name]
        print(
            f"{name:10}  {row['final_input_tokens']:12}  {row['peak_input_tokens']:11}  "
            f"{row['cache_read_share']:10.2%}  {row['pass_rate']:9.2%}  "
            f"{row['compactions']:5}  {row['usage']['calls']:5}  "
            f"{row['unknown_usage_calls']:7}  {row['usage']['cost_usd']:.6f}"
        )
    print("crossover turn:", report["crossover_turn"])


if __name__ == "__main__":
    asyncio.run(main())
