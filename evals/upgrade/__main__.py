"""Run the upgrade cells and summarise them. The protocol is in the package docstring.

python -m evals.upgrade run --python <interpreter with dbos and langgraph> --out FILE
python -m evals.upgrade summary FILE
python -m evals.upgrade show dbos-patched split
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .changes import CHANGES, compatibility_lines, source, statements
from .world import FRESH, OLD, TIMER, judge, read

ROOT = Path(__file__).parents[2]
START = 90.0  # a loaded laptop imports slowly
PATIENCE = 75.0  # DQX's lease is 30 s and the timer 15 s; the rest is slack


@dataclass(frozen=True)
class Arm:
    engine: str
    careful: bool = False
    pinned: bool = False
    side_by_side: bool = False


ARMS = {
    "dqx-plain": Arm("dqx"),
    "dqx-careful": Arm("dqx", careful=True),
    "dbos-default": Arm("dbos"),
    "dbos-side-by-side": Arm("dbos", side_by_side=True),
    "dbos-pinned-unpatched": Arm("dbos", pinned=True),
    "dbos-patched": Arm("dbos", careful=True, pinned=True),
    "langgraph-plain": Arm("graph"),
    "langgraph-careful": Arm("graph", careful=True),
}


class Cell:
    """One arm and one change: an old release, a new release, 24 tasks."""

    def __init__(self, arm: Arm, change: str, directory: Path, python: Path) -> None:
        self.arm, self.change, self.directory, self.python = (
            arm,
            change,
            directory,
            python,
        )
        for release, text in (
            ("old", source(arm.engine, "none", careful=False)),
            ("new", source(arm.engine, change, arm.careful)),
        ):
            (directory / release).mkdir()
            (directory / release / "loop.py").write_text(text)

    def launch(self, release: str) -> subprocess.Popen[bytes]:
        env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}
        env |= {
            "PYTHONPATH": f"{self.directory / release}{os.pathsep}{ROOT}",
            "UPGRADE_DIR": str(self.directory),
            "UPGRADE_RELEASE": release,
        }
        if self.arm.pinned:
            env["UPGRADE_VERSION"] = "1.0.0"
        if self.arm.side_by_side:
            env["UPGRADE_SIDE_BY_SIDE"] = "1"
        with (self.directory / f"{release}.log").open("wb") as log:
            return subprocess.Popen(
                [self.python, "-P", "-m", "evals.upgrade.release", self.arm.engine],
                env=env,
                stdout=log,
                stderr=log,
            )

    def tasks(self, *kinds: str) -> set[str]:
        return {row["task"] for row in read(self.directory) if row["kind"] in kinds}

    def run(self) -> list[dict[str, Any]]:
        old = self.launch("old")
        new: subprocess.Popen[bytes] | None = None
        try:
            self._wait(START, lambda: self.tasks("parked") >= set(OLD), old)
            time.sleep(1)  # let the last wait reach the disk
            self._check_parked()
            released = time.time()
            if self.arm.side_by_side:
                (self.directory / "released").touch()
            else:
                old.send_signal(signal.SIGKILL)
                old.wait()
            new = self.launch("new")
            everyone = {*OLD, *FRESH}
            self._wait(
                PATIENCE, lambda: self.tasks("finished", "failed") >= everyone, None
            )
        finally:
            for process in filter(None, (old, new)):
                if process.poll() is None:
                    process.kill()
                    process.wait()
        rows = read(self.directory)
        results = [
            judge(rows, task, "none" if task_is_old(self.arm, task) else self.change)
            for task in [*OLD, *FRESH]
        ]
        for result in results:
            if at := result.pop("ended_at"):
                result["seconds_after_release"] = round(at - released, 1)
        return results

    def _wait(
        self,
        limit: float,
        done: Callable[[], bool],
        process: subprocess.Popen[bytes] | None,
    ) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline and not done():
            if process and process.poll() is not None:
                break
            time.sleep(0.2)
        if process and not done():
            log = (self.directory / "old.log").read_text()[-2000:]
            raise RuntimeError(f"the old release never got every task in place\n{log}")

    def _check_parked(self) -> None:
        """Every task must still be where the old release was meant to be caught."""
        last: dict[str, dict[str, Any]] = {}
        for row in read(self.directory):
            last[row["task"]] = row
        moved = [task for task, row in last.items() if row["kind"] != "parked"]
        timers = [r["at"] for r in last.values() if r.get("place") == "timer"]
        if moved or time.time() - min(timers) > TIMER - 1:
            raise RuntimeError(f"moved on before the release: {moved}")


def task_is_old(arm: Arm, task: str) -> bool:
    """Side by side, a task finishes under the loop it started with."""
    return arm.side_by_side and task in OLD


def run(args: argparse.Namespace) -> None:
    done = {(r["arm"], r["change"], r["repeat"]) for r in load(args.out)}
    commit = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--short=8", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    for repeat in range(args.repeats):
        for change in args.changes:
            for name in args.arms:
                if (name, change, repeat) in done:
                    continue
                with TemporaryDirectory(prefix="upgrade-") as folder:
                    started = time.monotonic()
                    cell = Cell(ARMS[name], change, Path(folder), args.python)
                    results = cell.run()
                key = {"arm": name, "change": change, "repeat": repeat}
                spent = {"cell_seconds": round(time.monotonic() - started, 1)}
                with args.out.open("a") as sink:
                    for result in results:
                        print(
                            json.dumps(key | result | spent | {"commit": commit}),
                            file=sink,
                        )
                good = sum(r["correct"] for r in results if r["task"] in OLD)
                print(f"{name:22} {change:10} {good}/{len(OLD)} correct", flush=True)


def load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def summary(args: argparse.Namespace) -> None:
    rows = load(args.out)
    print(f"commits {sorted({row['commit'] for row in rows})}")
    print(
        "| arm | change | correct | finished | stuck | failed | wrong answer "
        "| repeated effects | missing effects | extra approvals | compat lines "
        "| ended on the old loop | last task ended after |"
    )
    print("|---|---|" + "---:|" * 11)
    for name in ARMS:
        for change in CHANGES:
            cell = [
                r
                for r in rows
                if (r["arm"], r["change"]) == (name, change) and r["task"] in OLD
            ]
            if cell:
                print(table_row(name, change, cell))
    print(f"cells whose repeats disagree: {disagreements(rows) or 'none'}")
    fresh = [row for row in rows if row["task"] in FRESH]
    good = sum(row["correct"] for row in fresh)
    print(f"tasks started on the new release: {good} of {len(fresh)} correct")
    print("size of the old loop: ", end="")
    sizes = {
        e: len(statements(source(e, "none", False))) for e in ("dqx", "dbos", "graph")
    }
    print(", ".join(f"{engine} {size} lines" for engine, size in sizes.items()))


def disagreements(rows: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    """Every cell is meant to be deterministic, so repeats are a check, not a sample."""
    seen: dict[tuple[str, str, str], set[str]] = {}
    for row in rows:
        verdict = {
            k: row[k] for k in ("outcome", "repeated", "missing", "approvals_asked")
        }
        key = (row["arm"], row["change"], row["task"])
        seen.setdefault(key, set()).add(json.dumps(verdict))
    return sorted({key[:2] for key, verdicts in seen.items() if len(verdicts) > 1})


def table_row(name: str, change: str, cell: Sequence[dict[str, Any]]) -> str:
    arm = ARMS[name]
    outcomes = Counter(row["outcome"] for row in cell)
    lines = compatibility_lines(arm.engine, change) if arm.careful else 0
    asked = sum(
        max(0, row["approvals_asked"] - row["task"].startswith("approval"))
        for row in cell
    )
    ends = [row["seconds_after_release"] for row in cell if row["ended_on"]]
    values = [
        f"{sum(row['correct'] for row in cell)}/{len(cell)}",
        outcomes["finished"],
        outcomes["stuck"],
        outcomes["failed"],
        outcomes["wrong answer"],
        sum(len(row["repeated"]) for row in cell),
        sum(len(row["missing"]) for row in cell),
        asked,
        lines,
        sum(row["ended_on"] == "old" for row in cell),
        f"{max(ends):.0f} s" if ends else "never",
    ]
    return f"| {name} | {change} | " + " | ".join(map(str, values)) + " |"


def show(args: argparse.Namespace) -> None:
    arm = ARMS[args.arm]
    print(source(arm.engine, args.change, arm.careful))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    command = commands.add_parser("run")
    command.set_defaults(action=run)
    command.add_argument("--python", type=Path, default=Path(sys.executable))
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    command.add_argument("--changes", nargs="+", choices=CHANGES, default=list(CHANGES))
    command.add_argument("--repeats", type=int, default=1)
    command = commands.add_parser("summary")
    command.set_defaults(action=summary)
    command.add_argument("out", type=Path)
    command = commands.add_parser("show")
    command.set_defaults(action=show)
    command.add_argument("arm", choices=ARMS)
    command.add_argument("change", choices=CHANGES)
    args = parser.parse_args()
    args.action(args)


if __name__ == "__main__":
    main()
