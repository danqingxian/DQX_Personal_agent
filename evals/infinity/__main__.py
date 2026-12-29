"""How much does DQX's browser gain from a better page description and from lists of steps?

    python -m evals.infinity check                     # verifiers must refuse the untouched app
    python -m evals.infinity pick                      # freeze the task lists, once
    python -m evals.infinity run main --arms A B0 B1 B2 --tasks 60 --budget 7200
    python -m evals.infinity summary main

`run` appends one line per finished run and skips finished ones when started
again. Run it with the benchmark's own Python and with the proxy key set.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from io import BytesIO
from pathlib import Path
from typing import Any, NamedTuple

from evals.infinity import tasks
from evals.infinity.summary import summarize

type Data = dict[str, Any]

REPO = Path(__file__).parents[2]
RUNS = tasks.BENCH / "runs"
MODEL = "gpt-6.3-astra(low)"
PROXY = os.environ.get("PROXY_URL", "http://localhost:8317")
CALLS = 30
# The benchmark's own limit.
SECONDS = 600


class Arm(NamedTuple):
    script: str
    python: Path
    # Which commit's `dqx/` and `computer/` to run. None is the one under test.
    commit: str | None = None
    # Tools the model is not offered. Nobody is there to take over the browser.
    withhold: tuple[str, ...] = ("hand_over",)


ARMS = {
    "A": Arm("browser_use_arm", tasks.BENCH / ".venv/bin/python"),
    "B0": Arm(
        "dqx_arm",
        REPO / ".venv/bin/python",
        "7a08f392e3195c28a01bddb4fa6d316e8c829678",
    ),
    "B1": Arm(
        "dqx_arm",
        REPO / ".venv/bin/python",
        withhold=("hand_over", "browser_steps"),
    ),
    "B2": Arm("dqx_arm", REPO / ".venv/bin/python"),
}


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], capture_output=True, check=True
    ).stdout


def tree(commit: str) -> Path:
    """The product code of one commit, unpacked beside the runs."""
    path = tasks.BENCH / "arms" / commit
    if not path.exists():
        with tarfile.open(
            fileobj=BytesIO(git("archive", commit, "dqx", "computer"))
        ) as code:
            code.extractall(path, filter="data")
    return path


def read(path: Path) -> list[Data]:
    return [json.loads(line) for line in path.open()] if path.exists() else []


def last_json(path: Path) -> Data:
    lines = path.read_text().splitlines()
    return json.loads(lines[-1]) if lines else {}


class Outage(Exception):
    """The proxy refused calls until the meter gave up, which says nothing about the arm."""


def attempt(name: str, task: Data, repeat: int, commit: str, runs: Path) -> Data:
    """One run in a process, server and browser profile of its own."""
    arm = ARMS[name]
    app, number = task["app"], task["id"]
    folder = runs / f"{name}-{app}-{number}-{repeat}-{int(time.time())}"
    folder.mkdir(parents=True)
    used = arm.commit or commit
    code = tree(used)
    full = next(t for t in tasks.load(app) if t["id"] == number)
    with tasks.serve(app) as url:
        order = {
            "url": url,
            # The benchmark's own wording.
            "prompt": f"You are interacting with a web application at {url}. "
            f"Your task: {full['instruction']}",
            "folder": str(folder),
            "tree": str(code),
            "chromium": str(tasks.CHROMIUM),
            "withhold": arm.withhold,
            "model": MODEL,
            "proxy": PROXY,
            "limit": CALLS,
            "timeout": SECONDS,
        }
        env = os.environ | {
            "PYTHONPATH": f"{code}:{REPO}",
            "PLAYWRIGHT_CORE": str(tasks.BENCH / "node/node_modules/playwright-core"),
            "INFINITY_LEDGER": str(RUNS / "calls.log"),
        }
        with (
            (folder / "out.log").open("w") as out,
            (folder / "err.log").open("w") as err,
        ):
            started = time.monotonic()
            process = subprocess.Popen(
                [str(arm.python), "-P", "-m", f"evals.infinity.{arm.script}"],
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                env=env,
                text=True,
                # Its browser has to go with it when it hangs or crashes.
                start_new_session=True,
            )
            try:
                process.communicate(json.dumps(order), timeout=SECONDS * 3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            finally:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
            wall = time.monotonic() - started
        passed, message = tasks.verify(app, full, url)
    refused = read(folder / "refused.jsonl")
    if any("gave_up" in row for row in refused):
        raise Outage(folder.name)
    try:
        said = last_json(folder / "out.log")
    except ValueError:
        said = {}
    if process.returncode or not said:
        # Its time still counts. What only the process knew stays unknown.
        said = {
            "end": "crash",
            "seconds": wall - sum(row["seconds"] for row in refused),
            "error": (folder / "err.log").read_text()[-500:],
        }
    calls = read(folder / "calls.jsonl")
    return {
        "arm": name,
        "app": app,
        "task": number,
        "difficulty": task["difficulty"],
        "repeat": repeat,
        "passed": passed,
        "verifier": message,
        "calls": len(calls),
        "refused": len(refused),
        "input": sum(c["input"] for c in calls),
        "cached": None
        if any(c["cached"] is None for c in calls)
        else sum(c["cached"] for c in calls),
        "output": sum(c["output"] for c in calls),
        "model_seconds": sum(c["seconds"] for c in calls),
        "model": sorted({c["model"] for c in calls if c["model"]}),
        "commit": "browser-use 0.11.9" if name == "A" else used,
        "folder": folder.name,
    } | said


def run(args: argparse.Namespace) -> None:
    commit = git("rev-parse", "HEAD").decode().strip()
    if git("status", "--porcelain", "dqx", "computer"):
        raise SystemExit("Commit dqx/ and computer/ first: runs use the committed code")
    # Later commits that leave the product code alone do not split a result file.
    commit = git("log", "-1", "--format=%H", commit, "--", "dqx", "computer")
    commit = commit.decode().strip()
    frozen = json.loads(tasks.FROZEN.read_text())
    chosen = [
        task
        for task in frozen[args.list][: args.tasks]
        if not args.only or f"{task['app']}/{task['id']}" in args.only
    ]
    results = RUNS / f"{args.list}.jsonl"
    results.parent.mkdir(exist_ok=True)
    rows = read(results)
    if stale := {
        r["commit"] for r in rows if r["arm"] in ("B1", "B2") and r["commit"] != commit
    }:
        raise SystemExit(f"{results} has runs of other code: {stale}. Move it away")
    done = {(r["arm"], r["app"], r["task"], r["repeat"]) for r in rows}
    todo = [
        (arm, task, repeat)
        for repeat in range(args.repeats)
        for position, task in enumerate(chosen)
        # Which arm goes first rotates, so a slow hour does not land on one arm.
        for arm in args.arms[position % len(args.arms) :]
        + args.arms[: position % len(args.arms)]
        if (arm, task["app"], task["id"], repeat) not in done
    ]
    for arm in args.arms:
        tree(ARMS[arm].commit or commit)
    ledger = RUNS / "calls.log"
    before = len(ledger.open().readlines()) if ledger.exists() else 0
    lock, running, stop = threading.Lock(), 0, threading.Event()

    def one(job: tuple[str, Data, int]) -> None:
        nonlocal running
        arm, task, repeat = job
        with lock:
            spent = (len(ledger.open().readlines()) if ledger.exists() else 0) - before
            if stop.is_set() or spent + (running + 1) * CALLS > args.budget:
                stop.set()
                return
            running += 1
        try:
            row = attempt(arm, task, repeat, commit, RUNS / args.list)
        except Outage as outage:
            stop.set()
            print(
                "The proxy is out of reach, run not counted:", outage, file=sys.stderr
            )
            return
        finally:
            with lock:
                running -= 1
        with lock, results.open("a") as file:
            print(json.dumps(row, ensure_ascii=False), file=file)
        print(
            f"{arm} {task['app']} {task['id']} passed={row['passed']} end={row['end']} "
            f"calls={row['calls']} seconds={row.get('seconds', 0):.0f}",
            flush=True,
        )

    with ThreadPoolExecutor(args.workers) as pool:
        for future in [pool.submit(one, job) for job in todo]:
            future.result()
    if stop.is_set():
        raise SystemExit("Stopped early. Start again to go on from here")


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("pick")
    runner = commands.add_parser("run")
    runner.add_argument("list", choices=["dev", "main"])
    runner.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    runner.add_argument("--tasks", type=int, default=60)
    runner.add_argument("--only", nargs="+", help="some of them, as app/task_id")
    runner.add_argument("--repeats", type=int, default=1)
    runner.add_argument("--workers", type=int, choices=[1, 2], default=1)
    runner.add_argument("--budget", type=int, required=True, help="most model calls")
    reader = commands.add_parser("summary")
    reader.add_argument("list", choices=["dev", "main"])
    args = parser.parse_args()
    if args.command == "check":
        tasks.check()
    elif args.command == "pick":
        tasks.pick()
    elif args.command == "run":
        run(args)
    else:
        print(summarize(read(RUNS / f"{args.list}.jsonl")))


if __name__ == "__main__":
    main()
