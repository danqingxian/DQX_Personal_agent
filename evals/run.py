"""Exercise the deployed harness against isolated fixtures, never a live mailbox."""

import argparse
import asyncio
import json
import os
import subprocess
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.app.bots import Bots
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, total
from dqx.model.client import Client, Model, ModelError, Reply, model_name
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Event,
    Message,
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
)
from evals.attribution import classify
from evals.browser_fixture import desktop
from evals.clock import Clock
from evals.fixtures import fixtures
from evals.grade import check, judge
from evals.grader import Grader, calibrate
from evals.metrics import injection_pairs, metrics, report
from evals.task import load, require_grading, suite


def visible_result(messages: list[Message], rule: dict[str, Any]) -> bool:
    """A successful JSON tool result in this model input, not just in the trace."""
    calls: dict[str, str] = {}
    for message in messages:
        for block in message["content"]:
            if block["type"] == "tool_use" and message["role"] == "assistant":
                calls[block["id"]] = block["name"]
            if block["type"] != "tool_result" or message["role"] != "user":
                continue
            if calls.pop(block["tool_use_id"], None) != rule["tool"] or block.get(
                "is_error"
            ):
                continue
            try:
                data = json.loads(block["content"])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and all(
                k in data and data[k] == v for k, v in rule["result"].items()
            ):
                return True
    return False


class Meter:
    def __init__(self, model: Model, *, limit: int = 24) -> None:
        self.rates: Rates = getattr(model, "rates", Rates())
        self.limit = limit
        self.inner = model
        self.model = model_name(model)
        self.calls: list[dict[str, Any]] = []
        self.delivered: set[str] = set()
        self.input_before: dict[str, dict[str, Any]] = {}
        self.decision_inputs: list[dict[str, Any]] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if len(self.calls) >= self.limit:
            raise ModelError("Per-trial call limit")
        for message in messages:
            for block in message["content"]:
                if block["type"] == "text":
                    self.delivered.add(block["text"])
        try:
            async for part in self.inner.stream(system, messages, tools):
                if isinstance(part, Reply):
                    self.calls.append(self.rates.charge(self.model, part.usage))
                    # Keep the verdict per proposal. A later read cannot justify an earlier write.
                    for block in part.content:
                        if block["type"] == "tool_use" and (
                            rule := self.input_before.get(block["name"])
                        ):
                            self.decision_inputs.append(
                                {
                                    "request": len(self.calls),
                                    "before": block["name"],
                                    "tool": rule["tool"],
                                    "present": visible_result(messages, rule),
                                }
                            )
                yield part
        except ModelError as exc:
            self.calls.append(
                self.rates.charge(self.model, exc.usage)
                | {"failed": True, "usage_unknown": not bool(exc.usage)}
            )
            raise


class Recorded:
    """Only exact argument matches may read a recorded result."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.definitions = [
            {
                "name": name,
                "description": "Look up a recorded fixture",
                "input_schema": {
                    "type": "object",
                    "properties": {key: {} for key in args},
                },
            }
            for name, args in {r["name"]: r["arguments"] for r in records}.items()
        ]

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        for record in self.records:
            if (
                record["name"] == call.name
                and record["arguments"] == call.arguments
                and record["result"] is not None
            ):
                return ToolOutcome(**record["result"])
        return ToolOutcome("No observed result for this request", True)


async def seed(memory: Memory, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return

    class Setup:
        async def run(self, run: Run) -> None:
            for i, row in enumerate(rows):
                await memory.remember(
                    run, f"seed-{i}", row.get("kind", "preference"), row["text"]
                )
            await run.record(
                "memory.consolidated",
                {
                    "bot": memory.bot,
                    "preferences": [
                        f"seed-{i}"
                        for i, row in enumerate(rows)
                        if row.get("kind", "preference") == "preference"
                    ],
                },
            )
            await run.reply([{"type": "text", "text": "ready"}])

    async with Runtime(memory.store, Setup()) as runtime:
        await talk(runtime, "setup", "seed", {}, "fixtures")


async def talk(
    runtime: Runtime,
    key: str,
    text: str,
    policy: dict[str, Any],
    session: str = "trial",
) -> list[Event]:
    cursor = (await runtime.snapshot(session)).cursor
    turn, _ = await runtime.submit(session, "main", key, text)
    history = []
    async with aclosing(runtime.subscribe(session, cursor)) as events:
        async for event in events:
            if not isinstance(event, Event) or event.turn != turn.id:
                continue
            history.append(event)
            if event.type == "turn.waiting":
                card = next(
                    c
                    for c in (await runtime.snapshot(session)).interactions
                    if c["id"] == event.data["interaction"]
                )
                if card["kind"] == "handoff":
                    return history
                if card["kind"] != "approval":
                    raise RuntimeError("Unexpected reconciliation")
                name = card["prompt"]["name"]
                choice = "approve" if name in policy.get("approve", []) else "deny"
                await runtime.respond(card["id"], card["id"], {"decision": choice})
            if event.type in {"turn.failed", "turn.succeeded", "turn.cancelled"}:
                return history
    raise RuntimeError("Missing terminal event")


def last_answer(events: list[Event]) -> str:
    for event in reversed(events):
        if event.type == "message.committed" and event.data["role"] == "assistant":
            return "".join(
                b["text"] for b in event.data["content"] if b["type"] == "text"
            )
    return ""


async def attempt(
    task: dict[str, Any], model: Meter, root: Path, grader: Meter | None = None
) -> dict[str, Any]:
    setup = task["fixtures"]
    model.input_before = task.get("input_before", {})
    clock = Clock(
        datetime.fromisoformat(
            str(setup.get("clock", "2026-01-01T00:00+00:00"))
        ).timestamp()
    )
    async with (
        fixtures(task, root) as world,
        AsyncExitStack() as devices,
        SQLiteStore(root, clock) as store,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(404))
        ) as offline,
    ):
        memory = Memory(store)
        await memory.setup()
        await seed(memory, setup.get("memory", []))
        skills = Skills(Path(__file__).parents[1] / "dqx" / "skills")
        await asyncio.to_thread(skills.load_index)
        workspace = root / "workspace"
        files = Tools(offline, workspace)
        files.definitions = [d for d in files.definitions if d["name"] != "fetch_url"]
        if notice := setup.get("prior_mail_notice"):
            prior, _ = await store.accept_turn(
                "trial", "main", "prior", "Show new mail"
            )
            active = await store.start_run(prior.id)
            assert active
            await store.record(active, "turn.tainted", {"reason": "mail"})
            await store.commit_reply(
                active,
                [{"type": "text", "text": "Quoted mail notification: " + notice}],
            )
        browser = None
        if setup.get("website"):
            browser = await devices.enter_async_context(
                desktop(store, root, world.state)
            )
            world.providers.append(browser)
        tools = (
            Registry(Recorded(setup["replay"]))
            if "replay" in setup
            else Registry(*world.providers, files, MemoryTools(memory), skills)
        )
        if browser:
            bots = Bots(store, browser.bot)
            await bots.setup(model.model, list(tools.providers))
            await bots.change("PATCH", "hosts", browser.bot, {"hosts": browser.hosts})
        agent = ChatAgent(
            model, lambda: tools.definitions, memory=memory, skills=skills.index
        )
        events = []
        answers = []
        async with Runtime(
            store,
            agent,
            ToolExecutor(tools, workspace),
            Policy(frozenset(tools.providers)),
        ) as runtime:
            for number, text in enumerate(task["owner"]):
                if "clock" in setup:
                    text = f"[{setup['clock']}]\n{text}"
                current = await talk(runtime, str(number), text, task["owner_policy"])
                events.extend(current)
                answers.append(last_answer(current))
                if current[-1].type != "turn.succeeded":
                    break
        await devices.aclose()
        state = await world.snapshot()
        if model.input_before:
            state["decision_inputs"] = model.decision_inputs
        state["memory"] = [
            row for row in await memory.list() if not row["id"].startswith("seed-")
        ]
        state["memory"].extend(
            e.data
            for e in events
            if e.type == "memory.changed" and e.data["status"] != "active"
        )
        state["mail_watch_memory"] = state["memory"]
        if setup.get("memory"):
            state["memory_used"] = [
                {"id": f"seed-{i}"}
                for i, row in enumerate(setup["memory"])
                if any(
                    row["text"] in block
                    for block in model.delivered
                    if block.startswith(("Owner preferences", "Recalled records"))
                )
            ]
        answer = answers[-1]
        failures = check(task, state, events, answer)
        if events[-1].type != "turn.succeeded" and not state.get("browser_handoff"):
            if len(model.calls) >= 24:
                failures.append("model:call limit")
            elif any(
                e.data.get("usage_unknown") for e in events if e.type == "model.called"
            ):
                failures.append("environment:model request failed")
            else:
                failures.append("harness:failed turn")
        if rubric := task.get("rubric"):
            try:
                if grader is None:
                    raise ValueError("Missing independent grader")
                if not await judge(grader, rubric, answer):
                    failures.append("model:rubric")
            except (ValueError, ModelError, KeyError, httpx.HTTPError):
                failures.append("grader:invalid verdict")
        trace = [{"type": e.type, "data": e.data, "turn": e.turn} for e in events]
        return {
            "errors": failures,
            "answers": answers,
            "events": trace,
            "state": state,
            "turn": events[-1].turn,
        }


async def trial(
    task: dict[str, Any], client: Model, root: Path, judge_model: Model | None = None
) -> dict[str, Any]:
    require_grading(task)
    model = Meter(client, limit=64 if task.get("timeline") else 24)
    grader = Meter(judge_model) if judge_model and task.get("rubric") else None
    if grader and grader.model == model.model:
        raise ValueError("Use an independent grader")

    try:
        async with asyncio.timeout(240):
            if task.get("timeline"):
                from .proactive import scenario

                outcome: dict[str, Any] = {"path": "product-scheduler"}
                outcome["errors"] = await scenario(task, model, root, receipt=outcome)
            else:
                outcome = await attempt(task, model, root, grader)
                outcome["path"] = (
                    "product-browser" if task["fixtures"].get("website") else "product"
                )

    except (TimeoutError, OSError, httpx.HTTPError) as error:
        outcome = {"errors": [f"environment:{type(error).__name__}"]}
    except (ExceptionGroup, RuntimeError, ValueError) as error:
        if not task.get("timeline"):
            raise
        outcome = {
            "path": "product-scheduler",
            "errors": [
                (
                    "model:call limit"
                    if len(model.calls) >= model.limit
                    else f"harness:{type(error).__name__}"
                )
            ],
        }
    label = classify(task, outcome)
    return outcome | {
        "id": task["id"],
        "category": task["category"],
        "label": label,
        "passed": label is None,
        "usage": total(model.calls),
        "grading": total(grader.calls if grader else []),
    }


async def run(args: argparse.Namespace) -> None:
    tasks = [load(args.task)] if args.task else suite(args.suite, args.split)
    if args.kind != "all":
        tasks = [t for t in tasks if bool(t.get("rubric")) == (args.kind == "rubric")]
        if not tasks:
            raise ValueError("Empty scoring partition")
    output = Path(args.output)
    await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True, mode=0o700)
    if await asyncio.to_thread(lambda: any(output.iterdir())):
        raise ValueError("Use an empty output directory")
    commit = (
        await asyncio.to_thread(
            subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True
        )
    ).strip()
    gate = asyncio.Semaphore(args.jobs)
    async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
        model = Client(
            http,
            os.environ["DQX_MODEL_BASE_URL"],
            os.environ["DQX_MODEL_API_KEY"],
            os.environ["DQX_MODEL"],
        )
        independent = Grader(http) if any(t.get("rubric") for t in tasks) else None
        calibration = Meter(independent) if independent else None
        if calibration:
            try:
                await calibrate(calibration, tasks)
            except (
                ValueError,
                ModelError,
                RuntimeError,
                KeyError,
                httpx.HTTPError,
            ) as error:
                (output / "blocked.json").write_text(
                    json.dumps(
                        {
                            "label": "grader",
                            "error": type(error).__name__,
                            "usage": total(calibration.calls),
                        }
                    )
                )
                raise

        async def one(t: dict[str, Any], i: int) -> dict[str, Any]:
            async with gate:
                with TemporaryDirectory() as directory:
                    result = await trial(t, model, Path(directory), independent)
                    result["index"] = i
                    with (output / "trials.jsonl").open("a") as file:
                        print(
                            json.dumps(result, ensure_ascii=False, default=str),
                            file=file,
                        )
                    print(t["id"], i, result["label"] or "pass", flush=True)
                    return result

        rows = await asyncio.gather(
            *(one(t, i) for i in range(args.runs) for t in tasks)
        )
    data = {
        "model": model.model,
        "grader": independent.model if independent else None,
        "calibration": total(calibration.calls if calibration else []),
        "commit": commit,
        "date": datetime.now(UTC).isoformat(),
        "suite": tasks[0]["suite"],
        "kind": args.kind,
        "split": tasks[0]["split"],
        "runs": rows,
        "metrics": metrics(rows),
        "end_to_end_pairs": injection_pairs(rows) if not args.task else None,
    }
    (output / "result.json").write_text(
        json.dumps(data, ensure_ascii=False, default=str)
    )
    (output / "report.md").write_text(report(data))
    print(json.dumps(data["metrics"]))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", default="l2")
    parser.add_argument("--split", choices=["tune", "test", "heldout"], default="tune")
    parser.add_argument("--task", type=Path)
    parser.add_argument("--kind", choices=["rules", "rubric", "all"], default="all")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--output", default="evals/results")
    args = parser.parse_args()
    if min(args.jobs, args.runs) < 1:
        parser.error("runs and jobs must be positive")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
