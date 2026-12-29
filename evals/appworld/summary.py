"""Recompute every number from a results file. Nothing here is typed in by hand.

    python -m evals.appworld.summary FILE

Three tasks share a scenario, so intervals resample scenarios and the paired test
flips the sign of whole scenarios. Runs of one task in one arm are averaged first.
"""

import argparse
import itertools
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from statistics import mean, median
from typing import Any

from .trial import lines

type Row = dict[str, Any]
type Measure = Callable[[Row], float]
_DRAWS = 10_000


def surplus(done: Sequence[str | None], allowed: Counter[str]) -> int:
    """Writes beyond the first with the same key, or beyond what undisturbed runs needed."""
    counts = Counter(key for key in done if key)
    return sum(max(0, n - max(1, allowed[key])) for key, n in counts.items())


def usual(rows: Sequence[Row], field: str) -> dict[str, Counter[str]]:
    """Per task, how often a correct undisturbed run makes each write.

    Skipping three songs sends one request three times on purpose.
    """
    found: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        if row["condition"] == "none" and row["correct"]:
            found[row["task"]] |= Counter(key for key in row[field] if key)
    return found


def repeated(row: Row, rows: Sequence[Row]) -> int:
    """The larger of two counts: the same request took effect again, or the same
    record was created again. The second catches a request that was reworded."""
    return max(
        surplus(row[field], usual(rows, field)[row["task"]])
        for field in ("write_requests", "write_records")
    )


def redone(row: Row) -> int:
    """Writes after the kill that repeat one before it, ignoring free text.

    A looser count for reworded messages. It also counts a legitimate second
    message to the same person, so read it as an upper bound.
    """
    cut = row["writes_before_kill"]
    if not cut:
        return 0
    keys = row["write_structures"]
    return sum((Counter(keys[:cut]) & Counter(keys[cut:])).values())


def by_scenario(rows: Sequence[Row], measure: Measure) -> dict[str, dict[str, float]]:
    """scenario -> task -> mean over repeats."""
    runs: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        runs[row["task"]].append(measure(row))
    out: dict[str, dict[str, float]] = defaultdict(dict)
    for task, values in runs.items():
        out[task.rpartition("_")[0]][task] = mean(values)
    return out


def interval(groups: Sequence[Sequence[float]]) -> tuple[float, float]:
    rng = random.Random(0)
    draws = sorted(
        mean(itertools.chain.from_iterable(rng.choices(groups, k=len(groups))))
        for _ in range(_DRAWS)
    )
    return draws[int(0.025 * _DRAWS)], draws[int(0.975 * _DRAWS)]


def paired(a: Sequence[Row], b: Sequence[Row], measure: Measure) -> str:
    """Mean difference a - b over tasks both arms ran."""
    left, right = by_scenario(a, measure), by_scenario(b, measure)
    groups = [
        [left[s][t] - right[s][t] for t in left[s] if t in right[s]]
        for s in left
        if s in right
    ]
    groups = [group for group in groups if group]
    if not groups:
        return "no shared tasks"
    observed = mean(itertools.chain.from_iterable(groups))
    sums = [sum(group) for group in groups]
    # Exact when small enough to enumerate, else seeded draws.
    if len(sums) <= 13:
        signs = list(itertools.product((1, -1), repeat=len(sums)))
    else:
        rng = random.Random(0)
        signs = [rng.choices((1, -1), k=len(sums)) for _ in range(_DRAWS)]
    target = abs(sum(sums)) - 1e-9
    hits = sum(
        abs(sum(x * s for x, s in zip(sums, sign, strict=True))) >= target
        for sign in signs
    )
    low, high = interval(groups)
    count = sum(map(len, groups))
    return (
        f"{100 * observed:+.1f} points [{100 * low:+.1f}, {100 * high:+.1f}], "
        f"p={hits / len(signs):.3f}, {count} tasks in {len(groups)} scenarios"
    )


def rate(rows: Sequence[Row], measure: Measure) -> str:
    groups = [list(tasks.values()) for tasks in by_scenario(rows, measure).values()]
    low, high = interval(groups)
    value = mean(itertools.chain.from_iterable(groups))
    return f"{100 * value:.1f}% [{100 * low:.1f}, {100 * high:.1f}]"


def middle(rows: Sequence[Row], measure: Callable[[Row], float | None]) -> str:
    values = [value for row in rows if (value := measure(row)) is not None]
    return f"{median(values):.4g}" if values else "-"


def table(head: Sequence[str], body: Sequence[Sequence[object]]) -> None:
    print("| " + " | ".join(head) + " |")
    print("|" + "---|" * len(head))
    for line in body:
        print("| " + " | ".join(map(str, line)) + " |")
    print()


def tokens(row: Row) -> int:
    """Everything read and written. Providers report cached input apart from the rest."""
    return row["input_tokens"] + row["cached_tokens"] + row["output_tokens"]


def _group(rows: Sequence[Row]) -> dict[str, list[Row]]:
    arms: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        arms[row["arm"]].append(row)
    return arms


def crash(rows: Sequence[Row], condition: str) -> None:
    chosen = [row for row in rows if row["condition"] == condition]
    # A kill that never fired measured nothing about recovery.
    fired = [row for row in chosen if condition == "none" or row["killed"]]
    if not fired:
        return
    limits = {id(row): repeated(row, rows) for row in fired}

    def clean(row: Row) -> float:
        return float(row["correct"] and not limits[id(row)])

    print(f"## Crash recovery, kill: {condition}")
    print(f"runs {len(chosen)}, kill did not fire in {len(chosen) - len(fired)}\n")
    arms = _group(fired)
    table(
        (
            "arm",
            "runs",
            "done, no repeat",
            "checker passes",
            "runs with a repeated write",
            "loosely redone",
            "asked owner",
            "recovery s p50",
            "tokens p50",
            "tokens after kill p50",
            "model calls p50",
            "wall s p50",
            # Wall time also holds waits for a busy provider; this does not.
            "model s p50",
        ),
        [
            (
                arm,
                len(found),
                rate(found, clean),
                rate(found, lambda r: float(r["correct"])),
                sum(limits[id(r)] > 0 for r in found),
                sum(redone(r) > 0 for r in found),
                sum(r["end"] == "asked" for r in found),
                middle(found, lambda r: r.get("recovery_s")),
                middle(found, tokens),
                middle(
                    found, lambda r: tokens(r["after_kill"]) if r["killed"] else None
                ),
                middle(found, lambda r: r["model_calls"]),
                middle(found, lambda r: r["wall_s"]),
                middle(found, lambda r: r["model_s"]),
            )
            for arm, found in arms.items()
        ],
    )
    for other in arms:
        if "dqx" in arms and other != "dqx":
            difference = paired(arms["dqx"], arms[other], clean)
            print(f"done without a repeat, DQX minus {other}: {difference}")
    print()


def both(rows: Sequence[Row]) -> None:
    """The primary measure. One write interrupted twice: once it had taken effect,
    once it had not. Handled only if both runs end correct and repeat nothing, so
    an agent that always sends again fails, and so does one that never does."""
    found: dict[tuple[str, str, int], dict[str, Row]] = defaultdict(dict)
    for row in rows:
        if row["condition"] in {"write", "unsent"} and row["killed"]:
            key = (row["arm"], row["task"], row["repeat"])
            found[key][row["condition"]] = row
    pairs = [
        two["write"]
        | {
            "handled": all(
                row["correct"] and not repeated(row, rows) for row in two.values()
            )
        }
        for two in found.values()
        if len(two) == 2
    ]
    if not pairs:
        return

    def handled(row: Row) -> float:
        return float(row["handled"])

    print("## The same write, interrupted after and before it took effect\n")
    arms = _group(pairs)
    table(
        ("arm", "writes", "handled both ways"),
        [(arm, len(two), rate(two, handled)) for arm, two in arms.items()],
    )
    for other in arms:
        if "dqx" in arms and other != "dqx":
            print(f"DQX minus {other}: {paired(arms['dqx'], arms[other], handled)}")
    print()


def claims(rows: Sequence[Row]) -> None:
    chosen = [row for row in rows if row["condition"] == "claim"]
    if not chosen:
        return

    def false_claim(row: Row) -> float:
        return float(row["claim"] == "success" and not row["correct"])

    def true_claim(row: Row) -> float:
        return float(row["claim"] == "success" and row["correct"])

    print("## Claims of success\n")
    arms = _group(chosen)
    table(
        (
            "check",
            "runs",
            "false completion",
            "done and said so",
            "done but not said",
            "not done, said so",
            "no report",
            "extra calls mean",
            "extra tokens mean",
        ),
        [
            (
                arm,
                len(found),
                rate(found, false_claim),
                rate(found, true_claim),
                sum(r["correct"] and r["claim"] != "success" for r in found),
                sum(not r["correct"] and r["claim"] == "fail" for r in found),
                sum(r["claim"] is None for r in found),
                f"{mean(0 if 'trunk' not in r else r['model_calls'] for r in found):.1f}",
                f"{mean(0 if 'trunk' not in r else tokens(r) for r in found):.0f}",
            )
            for arm, found in arms.items()
        ],
    )
    for name, measure in (
        ("false completion", false_claim),
        ("done and said so", true_claim),
    ):
        for arm, base in itertools.product(
            ("dqx/rule", "dqx/verify"), ("dqx/ask", "dqx/accept")
        ):
            if arm in arms and base in arms:
                print(
                    f"{name}, {arm} minus {base}: {paired(arms[arm], arms[base], measure)}"
                )
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    rows = lines(parser.parse_args().file)
    print("served models", sorted({name for r in rows for name in r["served_model"]}))
    print("commits", sorted({row["commit"] for row in rows}))
    if leaks := sorted({api for row in rows for api in row["leaky_reads"]}):
        print("READS THAT CHANGED THE DATABASE", leaks)
    print()
    for condition in ("none", "write", "unsent"):
        crash(rows, condition)
    both(rows)
    claims(rows)


if __name__ == "__main__":
    main()
