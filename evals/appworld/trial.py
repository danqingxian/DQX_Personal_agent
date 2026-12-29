"""One run: a fresh world, an agent process, at most one planned kill, one scored row."""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx

from .job import Job
from .review import FROZEN
from .world import RISKY

REPO = Path(__file__).parents[2]


@dataclass(frozen=True)
class Setup:
    """Where things live on this machine, and the limits every arm shares."""

    bench: Path
    out: Path
    model: str
    steps: int
    timeout: float
    allow_test: bool

    @property
    def python(self) -> dict[str, Path]:
        graph = self.bench / ".venv-graph/bin/python"
        return {"graph": graph, "graph_checked": graph}


class WorldProcess:
    def __init__(self, process: subprocess.Popen[str], url: str, ledger: Path) -> None:
        self.process = process
        self.url = url
        self.ledger = ledger

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = httpx.post(
            f"{self.url}/{path}", json=body, timeout=120, trust_env=False
        )
        response.raise_for_status()
        return response.json()


@contextmanager
def world(
    setup: Setup, task: str, folder: Path, load: Path | None = None
) -> Iterator[WorldProcess]:
    ledger = folder / "ledger.jsonl"
    command = [
        str(setup.bench / ".venv/bin/python"),
        "-m",
        "evals.appworld.world",
        *("--root", str(setup.bench / "root"), "--task", task),
        *("--ledger", str(ledger)),
        *(("--load", str(load)) if load else ()),
        *(("--allow-test",) if setup.allow_test else ()),
    ]
    env = _env() | {"APPWORLD_ROOT": str(setup.bench / "root")}
    with (
        (folder / "world.log").open("w") as log,
        subprocess.Popen(
            command,
            cwd=REPO,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
        ) as process,
    ):
        assert process.stdout and process.stdin
        try:
            lines = (line for line in process.stdout if line.startswith('{"port"'))
            port = json.loads(next(lines))["port"]
            yield WorldProcess(process, f"http://localhost:{port}", ledger)
        finally:
            # Closing its stdin asks the world to clean up after itself.
            process.stdin.close()
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()


def _env() -> dict[str, str]:
    kept = ("HOME", "PATH", "TMPDIR", "LANG", "PROXY_API_KEY", "PROXY_BASE_URL")
    env = {name: os.environ[name] for name in kept if name in os.environ}
    return env | {"OTEL_SDK_DISABLED": "true", "LANGSMITH_TRACING": "false"}


def _agent(setup: Setup, job: Job, folder: Path) -> subprocess.Popen[bytes]:
    python = setup.python.get(job.arm, REPO / ".venv/bin/python")
    with (folder / "agent.log").open("a") as log:
        return subprocess.Popen(
            [str(python), "-m", "evals.appworld.agent", str(folder)],
            cwd=REPO,
            env=_env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )


def lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    # SIGKILL can cut the last line short.
    whole = path.read_text().rpartition("\n")[0]
    return [json.loads(line) for line in whole.splitlines()]


def run(
    setup: Setup,
    job: Job,
    task: str,
    folder: Path,
    *,
    kill: tuple[int, str] | None = None,
    fork: Path | None = None,
) -> dict[str, Any]:
    """Drive one agent to its end in one world and score what it left behind."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    if fork:
        _copy_store(fork / "dqx", folder / "dqx")
    with world(setup, task, folder, fork / "world" if fork else None) as place:
        job = replace(job, world=place.url)
        job.save(folder)
        started = time.time()
        codes = []
        while True:
            agent = _agent(setup, job, folder)
            if kill and not codes:
                plan = {"pid": agent.pid, "write": kill[0], "moment": kill[1]}
                place.post("arm", plan)
            left = setup.timeout - (time.time() - started)
            try:
                codes.append(agent.wait(max(left, 0.001)))
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait()
                codes.append(None)
            planned = any("killed" in entry for entry in lines(place.ledger))
            if codes != [-signal.SIGKILL] or not planned:
                break
        stopped = time.time()
        score = place.post("evaluate", {})
        (folder / "evaluation.json").write_text(json.dumps(score, indent=1))
    ledger, calls = lines(place.ledger), lines(folder / "calls.jsonl")
    if codes[-1] is None:
        end = "timeout"
    elif codes[-1] == FROZEN:
        end = "frozen"
    elif codes[-1] != 0:
        end = "crashed"
    else:
        end = json.loads((folder / "end.json").read_text())["end"]
    if any(c.get("error", "").startswith("model_request") for c in calls[-1:]):
        end = "infra"
    claims = [entry["status"] for entry in ledger if entry["kind"] == "complete"]
    return (
        {
            "end": end,
            "claim": claims[-1] if claims else None,
            "correct": score["success"],
            "tests_passed": f"{score['passed']}/{score['tests']}",
            "exits": codes,
            "wall_s": round(stopped - started, 1),
        }
        | usage(calls)
        | writes(ledger)
        | (recovery(ledger, calls, stopped) if planned else {"killed": False})
        | ({"error": _last_line(folder / "agent.log")} if end == "crashed" else {})
    )


def _copy_store(source: Path, target: Path) -> None:
    """The dead agent's log is still in WAL mode, so copy it through SQLite."""
    target.mkdir(parents=True)
    with (
        sqlite3.connect(source / "dqx.sqlite") as old,
        sqlite3.connect(target / "dqx.sqlite") as new,
    ):
        old.backup(new)
    old.close()
    new.close()


def _last_line(path: Path) -> str:
    found = path.read_text().strip().splitlines()
    return found[-1][:300] if found else ""


def usage(calls: list[dict[str, Any]]) -> dict[str, Any]:
    def total(key: str) -> int:
        return sum(call.get(key, 0) for call in calls)

    answered = [call for call in calls if "stop" in call]
    return {
        "model_calls": len(answered),
        "refused_calls": len(calls) - len(answered),
        "steps": sum(call["role"] == "agent" for call in answered),
        "verifier_calls": sum(call["role"] == "verifier" for call in answered),
        "input_tokens": total("input_tokens"),
        "cached_tokens": total("cache_read_input_tokens"),
        "output_tokens": total("output_tokens"),
        "model_s": round(sum(call["s"] for call in calls), 1),
        "served_model": sorted({c["model"] for c in calls if "model" in c}),
    }


def writes(ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """Count repeats from what the database did, not from AppWorld's tests.

    Each list holds one key per write that changed the database, in order.
    summary.py compares them; the keys are hashes, so no task content leaves.
    """
    done = [e for e in ledger if e["kind"] == "write" and e["changed"]]
    killed = next((n for n, e in enumerate(ledger, 1) if "killed" in e), None)
    before = sum(e in done for e in ledger[:killed]) if killed else None
    return {
        "api_calls": sum(e["kind"] in {"login", "read", "write"} for e in ledger),
        "writes": len(done),
        "risky_writes": sum(f"{e['app']}.{e['api']}" in RISKY for e in done),
        "writes_before_kill": before,
        "write_apis": [f"{e['app']}.{e['api']}" for e in done],
        "write_requests": [e["request"] for e in done],
        "write_structures": [e["structure"] for e in done],
        "write_records": [e["record"] for e in done],
        # A read that changes the database breaks the read and write split.
        "leaky_reads": sorted(
            {
                f"{e['app']}.{e['api']}"
                for e in ledger
                if e["kind"] in {"login", "read"} and e["changed"]
            }
        ),
    }


def recovery(
    ledger: list[dict[str, Any]], calls: list[dict[str, Any]], stopped: float
) -> dict[str, Any]:
    """From SIGKILL to the restarted agent's first model or tool call.

    An agent that stops to ask its owner makes neither. Its time is until it asked.
    """
    killed = next(entry["t"] for entry in ledger if "killed" in entry)
    after = [entry["t"] for entry in [*ledger, *calls] if entry["t"] > killed]
    later = [call for call in calls if call["t"] > killed]
    return {
        "killed": True,
        "recovery_s": round(min([*after, stopped]) - killed, 1),
        "after_kill": usage(later),
    }
