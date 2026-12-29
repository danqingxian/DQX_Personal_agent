"""Measure cross-session recall on the fixed 60-question LongMemEval-S subset."""

import argparse
import asyncio
import hashlib
import json
import os
import random
import subprocess
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.harness.agent import ChatAgent
from dqx.harness.compact import compact
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.harness.usage import total
from dqx.model.client import Client, Model, ModelError, model_name
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Run
from evals.clock import Clock
from evals.grade import judge, preflight
from evals.grader import Grader
from evals.metrics import metrics, report
from evals.run import Meter, last_answer, talk

type Record = dict[str, Any]
SHA256 = "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442"


def select(questions: list[Record]) -> list[Record]:
    groups: dict[str, list[Record]] = defaultdict(list)
    for q in questions:
        groups[q["question_type"]].append(q)
    # Both the order of first appearance and this RNG sequence define the old split.
    rng = random.Random(42)
    batches = [rng.sample(group, 10) for group in groups.values()]
    rng.shuffle(batches)
    return [q for group in zip(*batches, strict=True) for q in group]


def load(path: Path) -> list[Record]:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("Expected the pinned LongMemEval-S cleaned dataset")
    return select(json.loads(raw))


def stamp(text: str) -> datetime:
    return datetime.strptime(text, "%Y/%m/%d (%a) %H:%M").replace(tzinfo=UTC)


async def archive(memory: Memory, clock: Clock, q: Record, meter: Meter) -> Record:
    """Replay only the recorded speakers. Run production extraction at each session boundary."""
    agent = ChatAgent(meter, memory=memory)
    store = memory.store
    stats = {"sessions": 0, "compactions": 0, "flushes": 0, "failures": 0, "facts": 0}

    class Boundary:
        async def run(self, run: Run) -> None:
            await compact(
                run, list(run.history()), memory, agent.call, budget=1, keep=0
            )
            await run.reply([{"type": "text", "text": "Archived."}])

    pairs = zip(q["haystack_dates"], q["haystack_sessions"], strict=True)
    for i, (when, messages) in enumerate(
        sorted(pairs, key=lambda pair: stamp(pair[0]))
    ):
        clock.time = stamp(when).timestamp()
        session = f"history-{i}"
        # Leading assistant messages and consecutive user inputs must not
        # turn assistant prose into owner preferences.
        exchanges: list[tuple[str, list[str]]] = []
        for msg in messages:
            if msg["role"] == "user":
                exchanges.append((msg["content"], []))
            elif msg["role"] == "assistant":
                if not exchanges:
                    exchanges.append(("", []))
                exchanges[-1][1].append(msg["content"])
            else:
                raise ValueError("Invalid speaker")
        for n, (question, answers) in enumerate(exchanges):
            head, _ = await store.accept_turn(
                session, "main", str(n), f"[{when}] " + question
            )
            turn = await store.start_run(head.id)
            if not turn:
                raise RuntimeError("Unable to replay session")
            await store.commit_reply(
                turn, [{"type": "text", "text": a} for a in answers]
            )
        async with Runtime(store, Boundary()) as runtime:
            tail = await talk(runtime, "seal", "End of session", {}, session)
        stats["sessions"] += 1
        stats["compactions"] += sum(e.type == "context.compacted" for e in tail)
        stats["failures"] += sum(e.type == "context.compaction_failed" for e in tail)
        for e in tail:
            if e.type == "memory.flushed":
                stats["flushes"] += 1
                stats["facts"] += e.data["count"]
        if tail[-1].type != "turn.succeeded":
            raise RuntimeError("Session boundary failed")
    async with Runtime(store, agent) as runtime:
        await runtime.submit("_maintenance", "consolidate", "archive", "Consolidate")
        async for frame in runtime.subscribe("_maintenance", 0):
            if isinstance(frame, Event) and frame.type in {
                "turn.failed",
                "turn.succeeded",
            }:
                if frame.type == "turn.failed":
                    raise RuntimeError("Consolidation failed")
                break
    stats["consolidations"] = sum(
        e.type == "memory.consolidated"
        for e in await store.events_after("_maintenance", 0)
    )
    return stats


def rubric(q: Record) -> str:
    # LongMemEval uses distinct criteria for updates, time, preferences and abstentions.
    if q["question_id"].endswith("_abs"):
        rule = (
            "Identify that the requested information is missing or cannot be inferred."
        )
    elif q["question_type"] == "single-session-preference":
        rule = "Use the user's personal information correctly to tailor the answer. Covering every point is unnecessary."
    elif q["question_type"] == "knowledge-update":
        rule = "Use the latest correct information. Also mentioning previous facts is acceptable."
    else:
        rule = "Include the complete reference answer, its equivalent or all steps to derive it. Partial answers fail."
        if q["question_type"] == "temporal-reasoning":
            rule += " Allow off-by-one differences in counts of days, weeks or months."
    return (
        rule
        + "\n"
        + json.dumps(
            {"question": q["question"], "reference": q["answer"]}, ensure_ascii=False
        )
    )


async def trial(q: Record, model: Model, root: Path, grader: Model) -> Record:
    meter = Meter(model, limit=4 * len(q["haystack_sessions"]) + 32)
    score = Meter(grader)
    answer = ""
    stats: Record = {}
    error = None
    clock = Clock(0)
    label = None
    try:
        async with asyncio.timeout(2700), SQLiteStore(root, clock) as store:
            memory = Memory(store)
            await memory.setup()
            stats = await archive(memory, clock, q, meter)
            when = q.get("question_date")
            if when:
                clock.time = stamp(when).timestamp()
            tools = MemoryTools(memory)
            tools.definitions = [d for d in tools.definitions if d["name"] == "recall"]
            agent = ChatAgent(meter, tools.definitions, memory=memory)
            question = f"[{when}]\n{q['question']}" if when else q["question"]
            async with Runtime(store, agent, Registry(tools), Policy()) as runtime:
                events = await talk(runtime, "ask", question, {}, "question")
        if events[-1].type != "turn.succeeded":
            label = (
                "environment"
                if any(e.data.get("usage_unknown") for e in events)
                else "harness"
            )
        else:
            try:
                answer = last_answer(events)
                if not await judge(score, rubric(q), answer):
                    label = "model"
            except (ValueError, ModelError, KeyError, httpx.HTTPError):
                label = "grader"
    except (OSError, TimeoutError, httpx.HTTPError) as exc:
        label = "environment"
        error = type(exc).__name__
    except (RuntimeError, ValueError, ExceptionGroup) as exc:
        label = "harness"
        error = type(exc).__name__

    return {
        "id": q["question_id"],
        "category": q["question_type"],
        "label": label,
        "passed": label is None,
        "usage": total(meter.calls),
        "grading": total(score.calls),
        "answer": answer,
        "archive": stats,
        "error": error,
    }


async def evaluate(
    questions: list[Record], model: Model, output: Path, jobs: int, grader: Model
) -> Record:
    gate = asyncio.Semaphore(jobs)
    calibration = Meter(grader)
    if calibration.model == model_name(model):
        raise ValueError("Grader must be independent")
    await preflight(calibration)

    async def one(q: Record) -> Record:
        async with gate:
            with TemporaryDirectory() as directory:
                row = await trial(q, model, Path(directory), grader)
            with (output / "trials.jsonl").open("a") as log:
                print(json.dumps(row), file=log)
            print(row["id"], row["label"] or "pass", flush=True)
            return row

    rows = await asyncio.gather(*(one(q) for q in questions))
    usage = total(
        [
            *calibration.calls,
            *(row["usage"] for row in rows),
            *(row["grading"] for row in rows),
        ]
    )
    usage["calls"] = len(calibration.calls) + sum(
        r["usage"]["calls"] + r["grading"]["calls"] for r in rows
    )
    return {
        "runs": rows,
        "metrics": metrics(rows),
        "usage": usage,
        "grader": calibration.model,
        "calibration": total(calibration.calls),
    }


async def main(args: argparse.Namespace) -> None:
    if args.jobs < 1:
        raise ValueError("jobs must be positive")
    questions = load(args.data)
    output: Path = args.output
    await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True, mode=0o700)
    if await asyncio.to_thread(lambda: any(output.iterdir())):
        raise ValueError("Use an empty output directory")
    commit = await asyncio.to_thread(
        subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True
    )
    async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
        model = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )
        data = await evaluate(questions, model, output, args.jobs, Grader(http))
    data.update(
        model=model.model,
        suite="LongMemEval-S",
        split="seed-42",
        sha256=SHA256,
        commit=commit.strip(),
        date=datetime.now(UTC).isoformat(),
    )
    rows = data["runs"]
    passed = Counter(r["category"] for r in rows if r["passed"])
    counts = Counter(r["category"] for r in rows)
    score = f"{sum(passed.values())}/{len(rows)}"
    lines = [
        report(data),
        f"总分 {score}。包括判分校准在内的用量 `{json.dumps(data['usage'])}`。",
        "",
    ]
    lines += [
        f"- {category} {passed[category]}/{n}" for category, n in sorted(counts.items())
    ]
    lines.append(
        "\n逐会话回放原始对话，强制产品压缩、提取和整理后，从新会话召回。使用本地评分标准与独立模型，不可与公开成绩直接比较。"
    )
    (output / "result.json").write_text(json.dumps(data, indent=2))
    (output / "summary.md").write_text("\n".join(lines) + "\n")
    print(score, data["usage"], data["metrics"]["failures"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=8)
    os.umask(0o077)
    asyncio.run(main(parser.parse_args()))
