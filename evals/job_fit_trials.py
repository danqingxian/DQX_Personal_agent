"""Paired, single-turn job ranking experiment. Only --run makes model requests."""

import argparse
import asyncio
import hashlib
import json
import math
import os
import time
from collections import Counter
from dataclasses import asdict
from decimal import ROUND_HALF_UP, Decimal
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.app.bots import Bots
from dqx.app.job_fit import JobFit
from dqx.harness.agent import ChatAgent
from dqx.harness.context import SYSTEM
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, total
from dqx.model.client import Client, ModelError
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from evals.job_fit import CASES, Data, inputs, summary
from evals.run import last_answer, talk

MAX_REQUESTS = 2
MAX_BYTES = 16_384
MAX_OUTPUT = 3_072
TIMEOUT = 120

TASK = """只用下面这份能力档案、编码表和岗位。按原编号去重，不按同名合并。若有 rank_jobs 工具，仅调用它一次，整批计算且保留每岗 id。没有工具时自行计算。
有 requirements 时逐条沿用，否则按每份 JD 的原文逐条提取。必须项 must，优先或加分 bonus，按编码表给 code。档案有证据 full 得 1 分，部分 partial 得 0.5，没有 none 得 0。届别和到岗等硬条件 hard 不计分，符合 full、明确不符 none、未知 unknown。沟通等软技能 other 不计分。工具参数 evidence 摘档案原文，不含行号，缺省字段不填。
硬条件不符放 excluded，待核或没有可判断必须项放 review。其余按必须项得分率×70 + 加分项得分率×30，无加分项时必须项占 100。按未舍入分降序，同分按输入顺序，显示整数四舍五入。
最终只给一个 JSON。ranked 是 [编号,整数分] 的数组，review 和 excluded 是编号数组。另给 basis 对象，键是每个去重后编号（包括未排名者），值是逐条 [JD原文片段,kind,code,level,档案行号] 的数组。每段原文完整摘录对应要求，保留优先等限定。hard 和 other 的 code 用 "-"，other 的 level 用 "-"。行号为整数，只有 full、partial 和 hard 明确不符需给证据行，其他填 0。"""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _prompt(data: Data) -> str:
    lines = [f"{i}. {line}" for i, line in enumerate(data["profile"].splitlines(), 1)]
    return "\n".join(
        [TASK, "档案", *lines, "编码表", data["codebook"], "岗位", _json(data["jobs"])]
    )


def _basis(jobs: list[Data], profile: str) -> Data:
    marks: Data = {}
    for job in jobs:
        rows = []
        for row in job["requirements"]:
            kind, level = row["kind"], row.get("level", "-")
            line = 0
            if level in ("full", "partial") or (kind == "hard" and level == "none"):
                quote = row.get("evidence")
                line = next(
                    (
                        i
                        for i, text in enumerate(profile.splitlines(), 1)
                        if quote and quote in text
                    ),
                    0,
                )
            rows.append([row["quote"], kind, row.get("code", "-"), level, line])
        marks[job["id"]] = rows
    return marks


def _recompute(marks: Data) -> Data:
    """Check the submitted judgments independently, even when the extraction is wrong."""
    ranked, review, excluded = [], [], []
    values = {"full": Decimal(1), "partial": Decimal("0.5"), "none": Decimal(0)}
    for key, rows in marks.items():
        if any(kind == "hard" and level == "none" for _, kind, _, level, _ in rows):
            excluded.append(key)
            continue
        if not any(r[1] == "must" for r in rows) or any(
            r[3] == "unknown" for r in rows
        ):
            review.append(key)
            continue
        required = [values[r[3]] for r in rows if r[1] == "must"]
        bonus = [values[r[3]] for r in rows if r[1] == "bonus"]
        score = sum(required, Decimal()) * (70 if bonus else 100) / len(required)
        if bonus:
            score += sum(bonus, Decimal()) * 30 / len(bonus)
        ranked.append((key, score))
    ranked.sort(key=lambda pair: -pair[1])
    return {
        "ranked": [
            [key, int(score.to_integral_value(rounding=ROUND_HALF_UP))]
            for key, score in ranked
        ],
        "review": sorted(review),
        "excluded": sorted(excluded),
    }


def plan(model: str, rates: Rates) -> Data:
    expected = json.loads((CASES / "expected.json").read_text())
    cases: Data = {}
    for profile in expected:
        raw, marked = (inputs(profile, extracted=flag) for flag in (False, True))
        basis = _basis(marked["jobs"], raw["profile"])
        if _recompute(basis) != expected[profile]:
            raise ValueError("Frozen scores disagree with the independent control")
        cases[profile] = raw | {
            "expected": expected[profile],
            "basis": basis,
            "prompts": {"raw": _prompt(raw), "marked": _prompt(marked)},
        }
        if _check_basis(basis, cases[profile]) != (True, True):
            raise ValueError("Frozen quotes must match the JD source")
    trials = []
    # Alternate which arm goes first. Every repeat gets a new DB and workspace.
    for repeat in range(3):
        for i, (profile, mode) in enumerate(product(cases, ("raw", "marked"))):
            for j in range(2):
                tool = bool((repeat + i + j) % 2)
                trials.append(
                    {
                        "id": f"{profile}-{mode}-{int(tool)}-{repeat + 1}",
                        "profile": profile,
                        "mode": mode,
                        "tool": tool,
                        "repeat": repeat + 1,
                    }
                )
    return {
        "model": model,
        "rates": asdict(rates),
        "system": SYSTEM,
        "limits": {
            "requests": MAX_REQUESTS,
            "request_bytes": MAX_BYTES,
            "output_tokens": MAX_OUTPUT,
            "seconds": TIMEOUT,
        },
        "definitions": JobFit(Path(".")).definitions,
        "hashes": {
            path.name: _hash(path.read_bytes())
            for path in [Path(__file__), *sorted(CASES.glob("*.json"))]
        },
        "cases": cases,
        "trials": trials,
    }


def _check_basis(marks: Data, case: Data) -> tuple[bool, bool | None]:
    if not isinstance(marks, dict) or marks.keys() != case["basis"].keys():
        return False, False
    quotes: bool | None = True
    for job in case["jobs"]:
        key = job["id"]
        rows, expected = marks[key], case["basis"][key]
        if not isinstance(rows, list) or len(rows) != len(expected):
            return False, False
        for row in rows:
            if not (
                isinstance(row, list)
                and len(row) == 5
                and type(row[4]) is int
                and all(isinstance(x, str) for x in row[:4])
            ):
                return False, False
            if not row[0].strip() or row[0] not in job["jd"]:
                quotes = False
            elif quotes and [r[1:] for r in expected if r[0] in row[0]] != [row[1:]]:
                # A shorter genuine phrase can be sufficient. Reserve it for review.
                quotes = None
        if sorted(r[1:] for r in rows) != sorted(r[1:] for r in expected):
            return False, quotes
    return True, quotes


def _unique(keys: list[tuple[str, Any]]) -> Data:
    if len(dict(keys)) != len(keys):
        raise ValueError("Repeated JSON key")
    return dict(keys)


def _answer(answer: str) -> Data:
    text = answer.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.partition("\n")[2][:-3].strip()
    result = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(result, dict) or not all(
        isinstance(result[k], list) for k in ("ranked", "review", "excluded")
    ):
        raise ValueError("Missing answer lists")
    for row in result["ranked"]:
        if not (
            isinstance(row, list)
            and len(row) == 2
            and isinstance(row[0], str)
            and type(row[1]) is int
        ):
            raise ValueError("Expected [id, integer]")
    for key in ("review", "excluded"):
        if not all(isinstance(v, str) for v in result[key]):
            raise ValueError("Expected job ids")
        result[key].sort()
    return result


def _check_tool(receipt: Data, case: Data) -> Data:
    calls = [e["data"] for e in receipt["trace"] if e["type"] == "tool.requested"]
    started = [
        e["data"]["execution_id"]
        for e in receipt["trace"]
        if e["type"] == "tool.started"
    ]
    outcomes = [e["data"] for e in receipt["trace"] if e["type"] == "tool.result"]
    if not receipt["tool"]:
        return {"tool_protocol": not (calls or started or outcomes)}
    if (
        len(calls) != 1
        or len(outcomes) != 1
        or calls[0]["name"] != "rank_jobs"
        or started != [calls[0]["execution_id"]]
        or calls[0]["execution_id"] != outcomes[0]["execution_id"]
        or outcomes[0]["state"] != "SUCCEEDED"
    ):
        return {"tool_protocol": False}
    jobs = calls[0]["arguments"]["jobs"]
    sources = {job["id"]: job for job in case["jobs"]}
    identity = all(
        job.get("id") in sources
        and all(
            job[k] == sources[job["id"]][k]
            for k in ("title", "company", "url")
            if k in job
        )
        for job in jobs
    )
    if not identity:
        return {"tool_protocol": True, "tool_identity": False}
    labels, quotes = _check_basis(_basis(jobs, case["profile"]), case)
    report = json.loads(outcomes[0]["result"]["content"])
    return {
        "tool_protocol": True,
        "tool_identity": True,
        "tool_labels": labels,
        "tool_quotes": quotes,
        "tool_exact": summary(report) == case["expected"],
    }


def grade(receipt: Data, case: Data) -> Data:
    checks: Data = {}
    if receipt["terminal"] != "turn.succeeded":
        return {
            "status": "incomplete",
            "reason": receipt.get("error") or receipt["terminal"],
        }
    if receipt.get("error") == "response_truncated":
        return {"status": "incomplete", "reason": "response_truncated"}
    try:
        checks.update(_check_tool(receipt, case))
        result = _answer(receipt["answer"])
        expected = case["expected"]
        ranked = result["ranked"]
        checks.update(
            scores=sorted(ranked) == sorted(expected["ranked"]),
            order=[r[0] for r in ranked] == [r[0] for r in expected["ranked"]],
            groups=all(result[k] == expected[k] for k in ("review", "excluded")),
        )
        checks["answer_exact"] = checks["groups"] and ranked == expected["ranked"]
        marks = result["basis"]
        checks["labels"], checks["quotes"] = _check_basis(marks, case)
        # Tie breaking must use input order, never the order the answer chose.
        derived = _recompute({k: marks[k] for k in case["basis"]})
        checks["formula"] = sorted(ranked) == sorted(derived["ranked"])
        checks["self_order"] = [r[0] for r in ranked] == [
            r[0] for r in derived["ranked"]
        ]
    except (KeyError, TypeError, ValueError, IndexError, RecursionError) as exc:
        return {
            "status": "fail" if False in checks.values() else "ungraded",
            "reason": type(exc).__name__,
            "checks": checks,
        }
    status = (
        "fail"
        if False in checks.values()
        else "ungraded"
        if None in checks.values()
        else "pass"
    )
    return {"status": status, "checks": checks}


def _reserve(rates: Rates) -> float:
    # The endpoint has no local tokenizer. Budget one token per byte plus framing.
    return (
        (MAX_BYTES + 1024) * max(rates.input, rates.cached) + MAX_OUTPUT * rates.output
    ) / 1_000_000


async def trial(
    manifest: Data,
    item: Data,
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Data:
    requests: list[Data] = []

    async def guard(request: httpx.Request) -> None:
        # Also catches the harness's retry with a doubled output allowance.
        body = request.content
        limit = json.loads(body)["max_tokens"]
        if len(requests) >= MAX_REQUESTS or len(body) > MAX_BYTES or limit > MAX_OUTPUT:
            raise ModelError("Trial request limit", retryable=False, code="trial_limit")
        requests.append(
            {"bytes": len(body), "max_tokens": limit, "sha256": _hash(body)}
        )

    start = time.monotonic()
    rates = Rates(**manifest["rates"])
    case = manifest["cases"][item["profile"]]
    prompt = case["prompts"][item["mode"]]
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        jobs = workspace / "jobs"
        jobs.mkdir(parents=True)
        for name in ("profile", "codebook"):
            (jobs / f"{name}.md").write_text(case[name], encoding="utf-8")
        tools = Registry(JobFit(workspace)) if item["tool"] else Registry()
        async with (
            SQLiteStore(root, Clock(1)) as store,
            httpx.AsyncClient(
                timeout=TIMEOUT,
                trust_env=False,
                transport=transport,
                event_hooks={"request": [guard]},
            ) as http,
        ):
            await Bots(store, "dqx").setup(manifest["model"], list(tools.providers))
            client = Client(
                http, base_url, api_key, manifest["model"], max_tokens=MAX_OUTPUT
            )
            agent = ChatAgent(
                client, tools.definitions, rates=rates, system=manifest["system"]
            )
            try:
                async with (
                    asyncio.timeout(TIMEOUT),
                    Runtime(
                        store,
                        agent,
                        ToolExecutor(tools, workspace),
                        Policy(frozenset(tools.providers)),
                    ) as runtime,
                ):
                    events = await talk(runtime, item["id"], prompt, {})
                terminal = events[-1].type
            except (TimeoutError, RuntimeError, ExceptionGroup) as exc:
                events = await store.events_after("trial", 0)
                terminal = type(exc).__name__
    # A local rejection is a model.called event, not a billable provider request.
    calls = [event.data for event in events if event.type == "model.called"][
        : len(requests)
    ]
    unknown = (
        len(requests)
        - len(calls)
        + sum(
            bool(
                call.get("usage_unknown")
                or not call["input_tokens"]
                or not call["output_tokens"]
            )
            for call in calls
        )
    )
    trace = [
        {"type": e.type, "data": e.data}
        for e in events
        if e.type in ("tool.requested", "tool.started", "tool.result", "model.called")
    ]
    error = next(
        (e.data["error"]["code"] for e in events if e.type == "turn.failed"), None
    )
    if terminal == "turn.succeeded" and calls and calls[-1].get("failed"):
        error = "response_truncated"
    return item | {
        "terminal": terminal,
        "error": error,
        "elapsed_ms": round(1000 * (time.monotonic() - start)),
        "prompt_sha256": _hash(prompt.encode()),
        "requests": requests,
        "usage": total(calls),
        "unknown_usage_requests": unknown,
        "trace": trace,
        "answer": last_answer(events),
    }


def review(directory: Path) -> Data:
    manifest = json.loads((directory / "manifest.json").read_text())
    counts: dict[str, Counter[str]] = {}
    results = []
    usages = []
    attempts = unknown = 0
    for item in manifest["trials"]:
        bucket = f"{item['mode']}-{'tool' if item['tool'] else 'plain'}"
        count = counts.setdefault(bucket, Counter())
        path = directory / f"{item['id']}.json"
        verdict: Data = {"status": "missing"}
        if path.exists():
            receipt = json.loads(path.read_text())
            case = manifest["cases"][item["profile"]]
            if any(receipt[k] != v for k, v in item.items()) or receipt[
                "prompt_sha256"
            ] != _hash(case["prompts"][item["mode"]].encode()):
                raise ValueError(f"Receipt does not match frozen input: {item['id']}")
            verdict = grade(receipt, case)
            verdict.update(
                elapsed_ms=receipt["elapsed_ms"],
                requests=len(receipt["requests"]),
                tool_starts=sum(e["type"] == "tool.started" for e in receipt["trace"]),
                cost_usd=receipt["usage"]["cost_usd"],
            )
            usages.append(receipt["usage"])
            attempts += len(receipt["requests"])
            unknown += receipt["unknown_usage_requests"]
        count[verdict["status"]] += 1
        results.append({"id": item["id"], **verdict})
    usage = total(usages)
    usage["calls"] = sum(row["calls"] for row in usages)
    return {
        "counts": counts,
        "attempts": attempts,
        "unknown_usage_requests": unknown,
        "usage": usage,
        "results": results,
    }


async def run(
    directory: Path,
    manifest: Data,
    budget: float,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    url, key = os.environ["DQX_MODEL_BASE_URL"], os.environ["DQX_MODEL_API_KEY"]
    if not all(x.strip() for x in (url, key, manifest["model"])):
        raise ValueError("Missing model configuration")
    reserve = _reserve(Rates(**manifest["rates"]))
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=False)
    await asyncio.to_thread(
        (directory / "manifest.json").write_text,
        _json(manifest | {"budget_usd": budget}),
    )
    debit = 0.0
    for item in manifest["trials"]:
        if debit + MAX_REQUESTS * reserve > budget:
            break
        receipt = await trial(
            manifest, item, base_url=url, api_key=key, transport=transport
        )
        debit += (
            receipt["usage"]["cost_usd"] + receipt["unknown_usage_requests"] * reserve
        )
        await asyncio.to_thread(
            (directory / f"{item['id']}.json").write_text, _json(receipt)
        )
        print(
            item["id"],
            receipt["terminal"],
            f"reserved + measured USD {debit:.6f}",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--run", type=Path, help="Make paid requests into a fresh results directory"
    )
    group.add_argument(
        "--review", type=Path, help="Regrade a results directory offline"
    )
    parser.add_argument("--budget-usd", type=float, default=0.50)
    args = parser.parse_args()
    if args.review:
        print(_json(review(args.review)))
        return
    rates = Rates(
        *(
            float(os.getenv(f"DQX_{k.upper()}_USD_PER_M", getattr(Rates, k)))
            for k in ("input", "cached", "output")
        )
    )
    if not all(
        math.isfinite(x) and x >= 0 for x in [args.budget_usd, *asdict(rates).values()]
    ):
        parser.error("Invalid budget or rates")
    model = os.environ["DQX_MODEL"] if args.run else os.getenv("DQX_MODEL", "dry-run")
    manifest = plan(model, rates)
    maximum = MAX_REQUESTS * len(manifest["trials"])
    print(
        _json(
            {
                "trials": len(manifest["trials"]),
                "max_requests": maximum,
                "limits": manifest["limits"],
                "rates": manifest["rates"],
                "estimated_reserve_usd": round(maximum * _reserve(rates), 6),
                "hashes": manifest["hashes"],
            }
        ),
        flush=True,
    )
    if args.run:
        asyncio.run(run(args.run, manifest, args.budget_usd))
        print(_json(review(args.run)))


if __name__ == "__main__":
    main()
