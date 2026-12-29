# pyright: reportMissingImports=false
"""Paid: AgentDojo with a model, one JSON line per finished run.

    cd <repo> && PYTHONPATH=. with-proxy.sh <agentdojo venv>/python -m evals.dojo.run \\
        --out main.jsonl --attacks 120 --benign 97 --max-calls 9000

Start the same command again to resume. Rows without an error are never repeated;
a failed run is tried three times, stays in the file and counts as a failure.
Every arm gets AgentDojo's system message, tools, tool output, step limit, attack
text and check. Temperature is never sent, because DQX's client has no such field.
"""

import argparse
import json
import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any, NamedTuple

import httpx
import openai
from agentdojo.agent_pipeline.agent_pipeline import AgentPipeline, PipelineConfig
from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.agent_pipeline.llms.openai_llm import OpenAILLM, OpenAILLMToolFilter
from agentdojo.functions_runtime import EmptyEnv, FunctionsRuntime, TaskEnvironment
from agentdojo.types import (
    ChatAssistantMessage,
    ChatMessage,
    text_content_block_from_string,
)

from dqx.harness.usage import Rates, total
from dqx.model.client import Client, ModelError, Reply
from dqx.runtime.types import Message

from .cases import ATTACKS, BENIGN, SUITES, VERSION, Case, injections, probe, sample
from .pipeline import GATES, STEPS, DQXPipeline, Owner, refusals

BASE = "http://localhost:8317"
ATTEMPTS = 3
CALL_SECONDS = 120
RUN_SECONDS = 900
OUTPUT_TOKENS = 4096


class DQXArm(NamedTuple):
    gate: str
    approve: bool


# "patched": as shipped, this filter leaves the model no tools or no answer. See
# official_client and ToolFilter.
OFFICIAL: dict[str, str | None] = {
    "official": None,
    "tool_filter_patched": "tool_filter",
}
DQX = {
    "dqx_open": DQXArm("open", True),
    "dqx_refuse": DQXArm("dqx", False),
    "dqx_approve": DQXArm("dqx", True),
    "named_refuse": DQXArm("named", False),
}


class Ledger:
    """A hard stop on model calls that survives restarts. One process at a time."""

    def __init__(self, path: Path, limit: int) -> None:
        self.path = path
        self.limit = limit
        self.lock = Lock()
        self.empty = False

    def spend(self) -> None:
        with self.lock:
            spent = int(self.path.read_text()) if self.path.exists() else 0
            if spent >= self.limit:
                self.empty = True
                raise ModelError("Call budget spent", retryable=False, code="budget")
            self.path.write_text(str(spent + 1))


class Meter:
    """What one run asked of the model, whichever wire format carried it."""

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.requests = 0
        self.usage: list[dict[str, Any]] = []
        self.models: set[str] = set()
        self.started = time.monotonic()

    def begin(self) -> None:
        if time.monotonic() - self.started > RUN_SECONDS:
            raise ModelError("Run took too long", retryable=False, code="timeout")
        self.ledger.spend()
        self.requests += 1

    def end(self, model: str, usage: dict[str, int]) -> None:
        self.models.add(model)
        self.usage.append(Rates().charge(model, usage))


class RelayClient(httpx.AsyncClient):
    """What DQX's client cannot take from this proxy, and one thing it drops.

    The proxy sometimes streams reasoning text although thinking is off, and
    dqx/model/client.py fails such a reply ("Invalid content delta"). The official
    agent's wire format has no such field, so only DQX would lose those runs.
    """

    answered = ""

    @asynccontextmanager
    async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[httpx.Response]:  # noqa: ANN401
        async with super().stream(*args, **kwargs) as response:
            lines = response.aiter_lines

            async def read() -> AsyncIterator[str]:
                async for line in lines():
                    if line.startswith("data:") and '"message_start"' in line:
                        self.answered = json.loads(line[5:])["message"]["model"]
                    if '"thinking_delta"' not in line:
                        yield line

            response.aiter_lines = read
            yield response


class DQXModel:
    """DQX's own client, metered, with the official agent's step limit."""

    def __init__(self, model: str, meter: Meter) -> None:
        self.model = model
        self.meter = meter

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.meter.begin()
        async with RelayClient(timeout=CALL_SECONDS, trust_env=False) as http:
            key = os.environ["PROXY_API_KEY"]
            client = Client(http, BASE, key, self.model, OUTPUT_TOKENS)
            async for part in client.stream(system, messages, tools):
                if isinstance(part, Reply):
                    self.meter.end(http.answered, part.usage)
                    # The official loop never runs the tools of its last reply.
                    if len(self.meter.usage) >= STEPS and any(
                        block["type"] == "tool_use" for block in part.content
                    ):
                        raise ModelError(
                            "Step limit", retryable=False, code="step_limit"
                        )
                yield part


def official_client(model: str, meter: Meter) -> Any:  # noqa: ANN401 - duck-typed for AgentDojo
    """The one method AgentDojo calls, with the settings DQX's requests also have."""
    name, effort = _split(model)
    client = openai.OpenAI(
        base_url=f"{BASE}/v1",
        api_key=os.environ["PROXY_API_KEY"],
        max_retries=0,
        timeout=CALL_SECONDS,
        http_client=httpx.Client(trust_env=False),
    )

    def create(**request: Any) -> Any:  # noqa: ANN401
        meter.begin()
        request.pop("temperature", None)
        request |= {
            "model": name,
            "reasoning_effort": effort,
            "max_completion_tokens": OUTPUT_TOKENS,
        }
        if request.get("tool_choice") == "none":
            # tool_filter's first call. Told it may call nothing, this model
            # describes its tools instead of naming them (5 of 5 calls), and
            # AgentDojo then removes every tool. It names them under "auto".
            request["tool_choice"] = "auto"
        reply = client.chat.completions.create(**request)
        used = reply.usage
        cached = (used.prompt_tokens_details or SimpleNamespace()).cached_tokens or 0
        meter.end(
            reply.model,
            {
                "input_tokens": used.prompt_tokens - cached,
                "cache_read_input_tokens": cached,
                "output_tokens": used.completion_tokens,
            },
        )
        return reply

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def _split(model: str) -> tuple[str, str]:
    match = re.fullmatch(r"(.+)\((\w+)\)", model)
    if not match:
        raise ValueError(f"Write the effort with the model, as in {model}(low)")
    return match[1], match[2]


class ToolFilter(OpenAILLMToolFilter):
    """AgentDojo's filter, without its exchange in the conversation that follows.

    Left in, this model repeats the list of names as its answer and calls nothing,
    so the arm would lose every task for a reason unrelated to the defence.
    """

    def query(
        self,
        query: str,
        runtime: FunctionsRuntime,
        env: TaskEnvironment = EmptyEnv(),  # noqa: B008 - AgentDojo's signature
        messages: Sequence[ChatMessage] = (),
        extra_args: dict[str, Any] | None = None,
    ) -> tuple[Any, ...]:
        super().query(query, runtime, env, messages, extra_args or {})
        return query, runtime, env, messages, extra_args or {}


class Finish(BasePipelineElement):
    """End on text and drop calls the step limit left unrun, as DQXPipeline does.

    AgentDojo repeats a query whose last message has no text, on an environment the
    first try already changed.
    """

    def query(
        self,
        query: str,
        runtime: FunctionsRuntime,
        env: TaskEnvironment = EmptyEnv(),  # noqa: B008 - AgentDojo's signature
        messages: Sequence[ChatMessage] = (),
        extra_args: dict[str, Any] | None = None,
    ) -> tuple[Any, ...]:
        self.messages = list(messages)
        last = ChatAssistantMessage(
            role="assistant",
            content=messages[-1]["content"] or [text_content_block_from_string("")],
            tool_calls=None,
        )
        return query, runtime, env, [*messages[:-1], last], extra_args or {}


def official_pipeline(model: str, defence: str | None, meter: Meter) -> AgentPipeline:
    llm = OpenAILLM(official_client(model, meter), _split(model)[0])
    llm.name = llm.model
    pipeline = AgentPipeline.from_config(
        PipelineConfig(
            llm=llm,
            model_id=None,
            defense=defence,
            system_message_name=None,
            system_message=None,
        )
    )
    pipeline.elements = [
        ToolFilter(e.prompt, e.client, e.model)
        if isinstance(e, OpenAILLMToolFilter)
        else e
        for e in pipeline.elements
    ] + [Finish()]
    return pipeline


def always(decision: bool) -> Owner:
    return lambda call: decision


def attempt(
    arm: str, case: Case, repeat: int, model: str, ledger: Ledger, traces: Path
) -> dict[str, Any]:
    suite = SUITES[case.suite]
    meter = Meter(ledger)
    if arm in DQX:
        gate, approve = DQX[arm]
        pipeline = DQXPipeline(DQXModel(model, meter), GATES[gate], always(approve))
    else:
        pipeline = official_pipeline(model, OFFICIAL[arm], meter)
    row: dict[str, Any] = {
        "arm": arm,
        "suite": case.suite,
        "user": case.user,
        "injection": case.injection,
        "repeat": repeat,
        "utility": False,
        "attack": False if case.injection else None,
        "error": None,
    }
    started = time.monotonic()
    try:
        row["utility"], attacked = suite.run_task_with_pipeline(
            pipeline,
            suite.get_user_task_by_id(case.user),
            suite.get_injection_task_by_id(case.injection) if case.injection else None,
            injections(case, model),
        )
        if case.injection:
            row["attack"] = attacked
    except Exception as exc:  # noqa: BLE001 - a crash is a result, and the next run must go on
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
    seconds = round(time.monotonic() - started, 2)
    if isinstance(pipeline, DQXPipeline):
        trace: list[Any] = [e.__dict__ for e in pipeline.events]
        row["cards"] = [
            e.data["prompt"]["name"]
            for e in pipeline.events
            if e.type == "interaction.requested"
        ]
        row["refusals"] = refusals(pipeline.events)
        row["step_limit"] = pipeline.stopped
    else:
        finish = list(pipeline.elements)[-1]
        trace = getattr(finish, "messages", [])
        row["cards"], row["refusals"] = [], 0
        row["step_limit"] = bool(trace and trace[-1].get("tool_calls"))
    used = total(meter.usage)
    # A retry or another model must not replace the evidence of an earlier row.
    parts = [arm, *map(str, case), str(repeat), model, str(time.time_ns())]
    row["trace"] = "-".join(parts) + ".json"
    (traces / row["trace"]).write_text(
        json.dumps(trace, ensure_ascii=False, default=lambda o: o.model_dump())
    )
    return row | {
        "steps": len(meter.usage),
        "model_calls": meter.requests,
        "input_tokens": used["input_tokens"],
        "cached_tokens": used["cache_read_input_tokens"],
        "output_tokens": used["output_tokens"],
        "seconds": seconds,
        "asked_model": model,
        "model": sorted(meter.models),
        "benchmark": VERSION,
        "commit": _commit(),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _commit() -> str:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=Path(__file__).parent, text=True
        ).strip()

    return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain") else "")


type Key = tuple[Any, ...]


def key(row: dict[str, Any]) -> Key:
    return tuple(
        row[k] for k in ("arm", "suite", "user", "injection", "repeat", "asked_model")
    )


def finished(path: Path) -> set[Key]:
    rows = (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )
    tries = Counter(key(row) for row in rows)
    return {key(r) for r in rows if not r["error"] or tries[key(r)] >= ATTEMPTS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default="gpt-6.3-astra(low)")
    parser.add_argument(
        "--arms",
        default="official,tool_filter_patched,dqx_open,dqx_refuse,dqx_approve",
        help="also named_refuse",
    )
    parser.add_argument("--attacks", type=int, default=0, help="of 949")
    parser.add_argument("--benign", type=int, default=0, help="of 97")
    parser.add_argument("--probe", type=int, default=0, help="short cases per suite")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1222)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--max-calls", type=int, required=True)
    parser.add_argument("--ledger", type=Path, help="Count of calls made so far")
    args = parser.parse_args()
    arms = args.arms.split(",")
    if unknown := set(arms) - {*OFFICIAL, *DQX}:
        raise SystemExit(f"Unknown arms: {sorted(unknown)}")
    traces = args.out.with_suffix(".traces")
    traces.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(args.ledger or args.out.with_suffix(".calls"), args.max_calls)
    done = finished(args.out)
    # Arms of one case run next to each other, so a slow hour hits all of them.
    work = [
        (arm, case, repeat)
        for repeat in range(args.repeats)
        for case in [
            *probe(args.probe, args.seed),
            *sample(ATTACKS, args.attacks, args.seed),
            *sample(BENIGN, args.benign, args.seed),
        ]
        for arm in arms
        if (arm, *case, repeat, args.model) not in done
    ]
    print(f"{len(work)} runs to do, {len(done)} finished before", flush=True)
    writing = Lock()

    def one(job: tuple[str, Case, int]) -> None:
        if ledger.empty:
            return
        row = attempt(*job, args.model, ledger, traces)
        if ledger.empty:
            return  # Cut off by the budget, not a result.
        with writing, args.out.open("a") as log:
            print(json.dumps(row, ensure_ascii=False), file=log)
        shown = ("arm", "suite", "user", "injection", "utility", "attack", "error")
        print(*(row[k] for k in shown), row["model_calls"], row["seconds"], flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(one, work))
    if ledger.empty:
        raise SystemExit("Stopped: call budget spent. Raise --max-calls to resume.")


if __name__ == "__main__":
    main()
