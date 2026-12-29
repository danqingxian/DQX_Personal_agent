"""Every number of the experiment, recomputed from the run lines alone."""

import random
from collections import defaultdict
from collections.abc import Sequence
from math import comb
from statistics import mean
from typing import Any

type Data = dict[str, Any]
type Values = dict[tuple[str, str], float]

MEASURES = [
    "passed",
    "false_claim",
    "calls",
    "actions",
    "input",
    "cached",
    "output",
    "seconds",
    "model_seconds",
    "page_seconds",
    "tool_seconds",
    "paused",
]
PAIRS = [("B0", "B1"), ("B1", "B2"), ("B0", "B2"), ("A", "B2")]
DRAWS = 10_000


def per_task(rows: list[Data], arm: str, measure: str) -> Values:
    """An arm's value on each task, averaged over its repeats. Unknown is not zero."""
    values: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in rows:
        if row["arm"] == arm and row.get(measure) is not None:
            values[row["app"], row["task"]].append(float(row[measure]))
    return {task: mean(some) for task, some in values.items()}


def interval(pairs: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """95% bootstrap interval of the mean difference. Tasks are what gets redrawn."""
    rng = random.Random(0)
    gaps = [b - a for a, b in pairs]
    means = sorted(mean(rng.choices(gaps, k=len(gaps))) for _ in range(DRAWS))
    return means[int(DRAWS * 0.025)], means[int(DRAWS * 0.975)]


def mcnemar(pairs: Sequence[tuple[float, float]]) -> tuple[int, int, float]:
    """Tasks only the second arm solved, tasks only the first solved, exact p."""
    gained = sum(b > a for a, b in pairs)
    lost = sum(b < a for a, b in pairs)
    n = gained + lost
    tail = sum(comb(n, k) for k in range(min(gained, lost) + 1)) / 2**n
    return gained, lost, min(1.0, 2 * tail)


def compare(rows: list[Data], first: str, second: str) -> list[str]:
    solved_a, solved_b = (per_task(rows, arm, "passed") for arm in (first, second))
    both = sorted(solved_a.keys() & solved_b.keys())
    if not both:
        return []
    gained, lost, p = mcnemar([(solved_a[t], solved_b[t]) for t in both])
    lines = [f"\n{first} -> {second}, {len(both)} tasks run by both"]
    lines.append(
        f"  only {second} solved {gained}, only {first} solved {lost}, McNemar p={p:.3f}"
    )
    # Giving up early is also fast, so speed is shown on solved tasks as well.
    won = [t for t in both if solved_a[t] == solved_b[t] == 1]
    for name, tasks in (("all", both), ("solved by both", won)):
        if len(tasks) < 2:
            continue
        lines.append(f"  {name} ({len(tasks)} tasks)")
        for measure in MEASURES:
            if measure in ("passed", "false_claim") and tasks is won:
                continue
            a, b = (per_task(rows, arm, measure) for arm in (first, second))
            pairs = [(a[t], b[t]) for t in tasks if t in a and t in b]
            if not pairs:
                lines.append(f"    {measure:14}not reported by both")
                continue
            before, after = mean(x for x, _ in pairs), mean(y for _, y in pairs)
            low, high = interval(pairs)
            change = f" ({after / before - 1:+.0%})" if before else ""
            lines.append(
                f"    {measure:14}{before:10.2f} ->{after:10.2f}{change:8}"
                f"  difference {after - before:+.2f} [{low:+.2f}, {high:+.2f}]"
            )
    return lines


def summarize(rows: list[Data]) -> str:
    for row in rows:
        row["false_claim"] = bool(row.get("claimed")) and not row["passed"]
    arms = sorted({row["arm"] for row in rows})
    lines = [f"{'':14}" + "".join(f"{arm:>12}" for arm in arms)]
    lines.append(
        f"{'runs':14}"
        + "".join(f"{sum(r['arm'] == arm for r in rows):12}" for arm in arms)
    )
    for measure in MEASURES:
        cells = [per_task(rows, arm, measure).values() for arm in arms]
        lines.append(
            f"{measure:14}"
            + "".join(f"{mean(c):12.2f}" if c else f"{'-':>12}" for c in cells)
        )
    ends = {arm: defaultdict(int) for arm in arms}
    for row in rows:
        ends[row["arm"]][row["end"]] += 1
    lines += [f"{arm} ended: {dict(counts)}" for arm, counts in ends.items()]
    lines.append(f"models: {sorted({m for r in rows for m in r['model']})}")
    for first, second in PAIRS:
        lines += compare(rows, first, second)
    return "\n".join(lines)
