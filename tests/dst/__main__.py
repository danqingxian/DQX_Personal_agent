"""Search seeds for broken invariants, replay one, or measure what the checker catches.

    python -m tests.dst run --seeds 0:20000 --seconds 600 --jobs 2 --out runs.jsonl
    python -m tests.dst summary runs.jsonl
    python -m tests.dst replay 4 --shrink
    python -m tests.dst mutants --seeds 0:500 --out mutants.jsonl

`--kernel PATH` tests the dqx/runtime of another checkout with this simulator.
"""

import argparse
import json
import multiprocessing as mp
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import dqx

from .mutants import MUTANTS, plant
from .sim import BUSY, FAULT_KINDS, Report, run
from .worker import quiet, simulate

ROOT = Path(__file__).parents[2]
# Failures a client, the model or the outside world would notice by themselves,
# as opposed to records that contradict each other.
OUTSIDE = (
    "card.",
    "client.",
    "effect.",
    "liveness.",
    "request.",
    "runtime.",
    "steer.",
    "stream.",
    "submit.",
    "transcript.",
)


def version(tree: Path, folder: str) -> str:
    """The last commit that changed the folder, and whether it was edited since."""

    def git(*args: str) -> str:
        command = ["git", "-C", str(tree), *args, "--", folder]
        return subprocess.run(
            command, check=False, capture_output=True, text=True
        ).stdout.strip()

    head = git("log", "-1", "--format=%h", "--abbrev=8") or "not in git"
    return head + ("-edited" if git("status", "--porcelain") else "")


def search(args: argparse.Namespace) -> None:
    """Append one line per seed. Seeds already in the file are skipped."""
    done = list(rows(args.out)) if args.out.exists() else []
    if others := {row["imported"] for row in done} - {str(args.kernel)}:
        raise SystemExit(f"{args.out} holds results of another kernel: {others}")
    seen = {row["seed"] for row in done}
    first, last = args.seeds
    jobs = ((s, args.faults) for s in range(first, last) if s not in seen)
    deadline = time.monotonic() + args.seconds
    versions = {
        "kernel": version(args.kernel, "dqx/runtime"),
        "simulator": version(ROOT, "tests/dst"),
    }
    with args.out.open("a") as sink, mp.Pool(args.jobs, quiet) as pool:
        for count, row in enumerate(pool.imap_unordered(simulate, jobs, 4), 1):
            print(json.dumps(row | versions), file=sink)
            if time.monotonic() > deadline:
                pool.terminate()
                break
    summary(args)


def rows(path: Path) -> Iterator[dict[str, Any]]:
    with path.open() as source:
        for line in source:
            yield json.loads(line)


def summary(args: argparse.Namespace) -> None:
    """Every number here is recomputed from the file."""
    seeds = known = effects = virtual = clean = 0
    real = 0.0
    turns: Counter[str] = Counter()
    coverage: Counter[str] = Counter()
    failures: dict[str, list[int]] = {}
    commits: set[str] = set()
    settled: list[int] = []
    for row in rows(args.out):
        seeds += 1
        known += row["known_limit"]
        effects += row["effects"]
        virtual += row["virtual_seconds"]
        real += row["seconds"]
        clean += not row["violations"]
        commits.add(f"kernel {row['kernel']}, simulator {row['simulator']}")
        settled.append(round(row["virtual_seconds"] - BUSY))
        turns.update(row["turns"])
        coverage.update(row["coverage"])
        for kind in sorted({signature(*v) for v in row["violations"]}):
            failures.setdefault(kind, []).append(row["seed"])
    print("\n".join(sorted(commits)))
    print(f"{seeds} seeds, {clean} clean, {virtual / 3600:.0f} virtual hours")
    print(f"{seeds / real:.1f} seeds per CPU second, turns {dict(turns)}")
    settled.sort()
    print(
        f"all turns ended {settled[seeds // 2]} s after faults stopped (median), "
        f"{settled[seeds * 99 // 100]} s (p99), {settled[-1]} s (worst)"
    )
    print(f"{effects} external effects, {known} repeats at the known limit")
    for kind, found in sorted(failures.items(), key=lambda item: -len(item[1])):
        print(f"{len(found):6} seeds  {kind}  first {sorted(found)[:5]}")
    print("coverage " + json.dumps(dict(sorted(coverage.items()))))


def signature(kind: str, detail: str) -> str:
    return f"{kind} [{detail}]" if kind.startswith(("runtime.", "loop.")) else kind


def replay(args: argparse.Namespace) -> None:
    def attempt(skip: frozenset[int]) -> Report:
        return run(args.seed, args.faults, skip)

    report = attempt(frozenset())
    again = attempt(frozenset())
    print(f"seed {args.seed}, digest {report.digest}, replays exactly: ", end="")
    print(report.digest == again.digest)
    if args.shrink and report.kinds:
        wanted = args.kind or report.violations[0].kind
        report = shrink(report, wanted, attempt)
        print(f"{wanted} still happens with {len(report.faults)} faults")
    for fault in report.faults:
        print(f"  {fault}")
    for violation in report.violations:
        print(f"{violation.kind}: {violation.detail}")
    print("\n".join(story(report)[-args.lines :]))


def shrink(
    report: Report, wanted: str, attempt: Callable[[frozenset[int]], Report]
) -> Report:
    """Leave out faults, one at a time, until each one left is needed."""
    skip: frozenset[int] = frozenset()
    needed: set[int] = set()
    total = len(report.faults)
    while untried := set(range(total)) - skip - needed:
        number = min(untried)
        smaller = attempt(skip | {number})
        if wanted in smaller.kinds:
            skip, report, needed = skip | {number}, smaller, set()
        else:
            needed.add(number)
    return report


def story(report: Report) -> list[str]:
    """The lines about the first broken turn, and the faults around it."""
    if not report.violations:
        return report.trace
    turn = report.violations[0].turn
    keep = ("FAULT", "VIOLATION", "starts", "exits", "faults stop")
    names = {turn} if turn else set()
    for line in report.trace:
        if turn and turn in line and "tool.requested" in line:
            names.add(line.split()[-2])
    lines = [
        line
        for line in report.trace
        if any(word in line for word in keep) or any(name in line for name in names)
    ]
    broken = next(n for n, line in enumerate(lines) if "VIOLATION" in line)
    return lines[: broken + 1]


def mutants(args: argparse.Namespace) -> None:
    """Plant each bug in a copy of the kernel and look for failures the original lacks."""
    first, last = args.seeds
    span = f"{first}:{last}"
    with TemporaryDirectory() as folder:
        base = Path(folder) / "baseline.jsonl"
        child(args.kernel, base, span, args.jobs)
        usual = {v[0] for row in rows(base) for v in row["violations"]}
        if args.baseline:  # A longer run knows about rarer failures.
            usual |= {v[0] for row in rows(args.baseline) for v in row["violations"]}
        print(f"failures of the unmodified kernel, not counted: {sorted(usual)}")
        for mutant in MUTANTS:
            tree = Path(folder) / mutant.name
            plant(mutant, args.kernel, tree)
            out = Path(folder) / f"{mutant.name}.jsonl"
            child(tree, out, span, args.jobs)
            caught: list[int] = []
            outside = 0
            kinds: Counter[str] = Counter()
            total = 0
            for row in rows(out):
                if row["imported"] != str(tree.resolve()):
                    raise SystemExit(f"{mutant.name} ran {row['imported']}")
                total += 1
                new = {v[0] for v in row["violations"]} - usual
                kinds.update(new)
                outside += any(kind.startswith(OUTSIDE) for kind in new)
                if new:
                    caught.append(row["seed"])
            result = {
                "mutant": mutant.name,
                "rule": mutant.rule,
                "seeds": total,
                "caught_by": len(caught),
                "caught_from_outside_by": outside,
                "first_seed": min(caught, default=None),
                "kinds": kinds.most_common(4),
                "kernel": version(args.kernel, "dqx/runtime"),
                "simulator": version(ROOT, "tests/dst"),
            }
            print(json.dumps(result), flush=True)
            if args.out:
                with args.out.open("a") as sink:
                    print(json.dumps(result), file=sink)


def child(kernel: Path, out: Path, seeds: str, jobs: int) -> None:
    under(
        kernel,
        ["run", "--seeds", seeds, "--jobs", str(jobs)]
        + ["--out", str(out), "--kernel", str(kernel)],
        stdout=subprocess.DEVNULL,
    ).check_returncode()


def under(
    kernel: Path, arguments: Sequence[str], stdout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run this module with DQX from `kernel` and the simulator from this checkout.

    A checkout has a `tests` package too, so only its DQX goes on the path. -P keeps
    this checkout's DQX, in the current directory, from coming first.
    """
    with TemporaryDirectory() as folder:
        Path(folder, "dqx").symlink_to(kernel / "dqx")
        return subprocess.run(
            [sys.executable, "-P", "-m", "tests.dst", *arguments],
            env=os.environ | {"PYTHONPATH": f"{folder}{os.pathsep}{ROOT}"},
            check=False,
            stdout=stdout,
        )


def span(text: str) -> tuple[int, int]:
    first, _, last = text.partition(":")
    return int(first), int(last)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for name, action in (
        ("run", search),
        ("replay", replay),
        ("mutants", mutants),
        ("summary", summary),
    ):
        command = commands.add_parser(name)
        command.set_defaults(action=action)
        command.add_argument("--kernel", type=Path, default=ROOT)
        command.add_argument(
            "--faults", type=lambda text: text.split(","), default=FAULT_KINDS
        )
        if name == "mutants":
            command.add_argument("--baseline", type=Path)
        if name == "summary":
            command.add_argument("out", type=Path)
        elif name == "replay":
            command.add_argument("seed", type=int)
            command.add_argument("--shrink", action="store_true")
            command.add_argument("--kind")
            command.add_argument("--lines", type=int, default=60)
        else:
            command.add_argument("--seeds", type=span, default=(0, 300))
            command.add_argument("--jobs", type=int, default=1)
            command.add_argument("--seconds", type=float, default=float("inf"))
            command.add_argument("--out", type=Path, required=name == "run")
    args = parser.parse_args()
    quiet()
    args.kernel = args.kernel.resolve()
    imported = Path(dqx.__file__).resolve().parents[1]
    if imported != args.kernel and args.action != mutants:
        raise SystemExit(under(args.kernel, sys.argv[1:]).returncode)
    args.action(args)


if __name__ == "__main__":
    main()
