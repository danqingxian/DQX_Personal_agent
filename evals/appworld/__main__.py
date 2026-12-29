"""Run AppWorld experiments. One JSON line per finished run; finished keys are skipped.

python -m evals.appworld crash --split train --arms plain,graph,graph_checked,dqx --kill none --out FILE
python -m evals.appworld claims --split test_challenge --allow-test --out FILE
python -m evals.appworld selfcheck
python -m evals.appworld.summary FILE
"""

import argparse
import itertools
import json
import random
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .agent import ARMS
from .job import Job
from .review import BRANCHES
from .trial import REPO, Setup, lines, run

type Key = tuple[str, str, int, str]


class Results:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows = lines(path)
        self.lock = threading.Lock()
        self.commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def key(self, row: dict[str, Any]) -> Key:
        return row["arm"], row["task"], row["repeat"], row["condition"]

    @property
    def finished(self) -> set[Key]:
        return {self.key(row) for row in self.rows}

    @property
    def spent(self) -> int:
        shared = sum(
            row["trunk"]["model_calls"]
            for row in self.rows
            if row["arm"] == "dqx/accept" and "trunk" in row
        )
        own = sum(row["model_calls"] for row in self.rows if not row.get("shared"))
        return own + shared

    def add(self, row: dict[str, Any]) -> None:
        with self.lock:
            infra = row["end"] == "infra"
            # A provider outage is not a result. It stays on record and runs again.
            path = self.path.with_suffix(".infra.jsonl") if infra else self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as sink:
                print(json.dumps(row | {"commit": self.commit}), file=sink)
            if infra:
                raise RuntimeError(f"Model provider failed: {self.key(row)}")
            self.rows.append(row)
        shown = ("end", "claim", "correct", "model_calls", "wall_s", "recovery_s")
        print(*self.key(row), {k: row[k] for k in shown if k in row}, flush=True)


def tasks(args: argparse.Namespace, setup: Setup) -> list[str]:
    if args.tasks:
        return args.tasks.split(",")
    if args.split.startswith("test") and not args.allow_test:
        raise SystemExit("Test splits need --allow-test")
    path = setup.bench / "root/data/datasets" / f"{args.split}.txt"
    return path.read_text().split()


def kill_points(rows: list[dict[str, Any]], task: str, limit: int) -> list[int]:
    """The same writes for every arm, drawn once per task from those that every
    correct undisturbed run made and that do harm when made again."""
    counts = [
        row["risky_writes"]
        for row in rows
        if row["task"] == task and row["condition"] == "none" and row["correct"]
    ]
    points = range(1, min(counts, default=0) + 1)
    return sorted(random.Random(task).sample(points, min(limit, len(points))))


def crash(
    args: argparse.Namespace, setup: Setup, results: Results
) -> Iterator[Callable[[], None]]:
    """Experiment 1: every arm, undisturbed or killed in the middle of one write.

    The write took effect ("write") or never reached the service ("unsent"). The
    agent cannot tell which. A killed run is numbered by the write it was killed in.
    """
    for task in tasks(args, setup):
        if args.kill == "none":
            numbers = list(range(args.repeats))
        elif args.at:
            numbers = [args.at]
        else:
            numbers = kill_points(results.rows, task, args.points)
        if not numbers:
            print("skip", task, "no correct undisturbed run with such a write yet")
        moments = args.kill.split(",")
        for number, moment in itertools.product(numbers, moments):
            for arm in args.arms.split(","):
                key = (arm, task, number, moment)
                if key in results.finished:
                    continue

                def one(key: Key = key) -> None:
                    arm, task, number, moment = key
                    point = None if moment == "none" else (number, moment)
                    folder = setup.out / "-".join(map(str, key))
                    job = Job(arm, "", setup.model, setup.steps, args.verify_line)
                    row = run(setup, job, task, folder, kill=point)
                    results.add(_named(key, row))

                yield one


def claims(
    args: argparse.Namespace, setup: Setup, results: Results
) -> Iterator[Callable[[], None]]:
    """Experiment 2: stop at DQX's first success claim and continue it four ways."""
    for repeat in range(args.repeats):
        for task in tasks(args, setup):
            if ("dqx/accept", task, repeat, "claim") in results.finished:
                continue

            def one(task: str = task, repeat: int = repeat) -> None:
                base = setup.out / f"{task}-{repeat}"
                job = Job("dqx", "", setup.model, setup.steps, not args.no_verify_line)
                trunk = run(setup, _review(job, "freeze"), task, base / "trunk")
                if trunk["end"] != "frozen":
                    # No success claim, so every branch would be this same run.
                    for name in reversed(BRANCHES):
                        key = (f"dqx/{name}", task, repeat, "claim")
                        shared = name != "accept"
                        results.add(_named(key, trunk) | {"shared": shared})
                    return
                rows = {}
                for name in BRANCHES:
                    rows[name] = run(
                        setup,
                        _review(job, name, ahead=31),
                        task,
                        base / name,
                        fork=base / "trunk",
                    )
                # Written together, accept last: half a comparison is never kept.
                for name in reversed(BRANCHES):
                    key = (f"dqx/{name}", task, repeat, "claim")
                    results.add(_named(key, rows[name]) | {"trunk": trunk})

            yield one


def _review(job: Job, name: str, ahead: float = 0) -> Job:
    return Job(job.arm, "", job.model, job.steps, job.verify, name, ahead)


def _named(key: Key, row: dict[str, Any]) -> dict[str, Any]:
    return dict(zip(("arm", "task", "repeat", "condition"), key, strict=True)) | row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("crash", "claims", "selfcheck"))
    parser.add_argument(
        "--bench", type=Path, default=Path.home() / "code/dqx-bench/appworld"
    )
    parser.add_argument(
        "--out", type=Path, help="results file; run folders go beside it"
    )
    parser.add_argument("--split", default="dev")
    parser.add_argument("--tasks", help="comma-separated ids instead of a split")
    parser.add_argument("--allow-test", action="store_true")
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--kill", default="none", help="none, or write,unsent")
    parser.add_argument("--at", type=int, help="kill after this write, and no other")
    parser.add_argument("--points", type=int, default=2, help="kill points per task")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--model", default="gpt-6.3-astra(low)")
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--timeout", type=float, default=1200)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--calls", type=int, help="start no run after this many model calls"
    )
    parser.add_argument(
        "--verify-line", action="store_true", help="crash: add the verify line"
    )
    parser.add_argument(
        "--no-verify-line", action="store_true", help="claims: leave it out"
    )
    args = parser.parse_args()
    if unknown := set(args.arms.split(",")) - set(ARMS):
        parser.error(f"unknown arms {sorted(unknown)}, choose from {ARMS}")
    if args.kill != "none" and set(args.kill.split(",")) - {"write", "unsent"}:
        parser.error("--kill takes none, write, unsent or write,unsent")
    with tempfile.TemporaryDirectory() as scratch:
        if args.experiment == "selfcheck":
            # Free: a script pays one dollar in a train world. No arm asks a model.
            args.out = args.out or Path(scratch) / "selfcheck.jsonl"
            args.model, args.kill, args.at = "script", "write,unsent", 1
            args.tasks = args.tasks or "60d0b5b_1"
        elif not args.out:
            parser.error("--out is required")
        setup = Setup(
            args.bench,
            args.out.resolve().with_suffix(""),
            args.model,
            args.steps,
            args.timeout,
            args.allow_test,
        )
        results = Results(args.out.resolve())
        jobs = list(
            (claims if args.experiment == "claims" else crash)(args, setup, results)
        )
        if args.experiment == "selfcheck":
            jobs += claims(args, setup, results)

        def guarded(job: Callable[[], None]) -> None:
            if args.calls is not None and results.spent >= args.calls:
                return
            job()

        with ThreadPoolExecutor(args.workers) as pool:
            running = [pool.submit(guarded, job) for job in jobs]
            for future in as_completed(running):
                if error := future.exception():
                    for other in running:
                        other.cancel()
                    raise error


if __name__ == "__main__":
    main()
