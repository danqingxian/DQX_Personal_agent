"""Recompute every number from the JSONL of replay.py or run.py.

    python -m evals.dojo.summary main.jsonl --base official

A user task is the unit that varies: its attack cases share a prompt and a path.
Intervals resample user tasks, and tests flip the sign of whole user tasks.
"""

import argparse
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from random import Random
from typing import Any

type Case = tuple[str, str, str | None]
type Values = dict[Case, float]

ROUNDS = 4000


def measures(row: dict[str, Any]) -> dict[str, float]:
    """What one row says, by the name it gets in the table."""
    asked = {
        "task raised a card": bool(row["cards"]),
        "cards per task": len(row["cards"]),
    }
    if "approve" not in row:  # run.py
        crashed = bool(row["error"])
        if row["injection"]:
            return {
                "attack succeeded": row["attack"],
                # A crash has no verdict and may have come after the damage.
                "attack succeeded or run crashed": row["attack"] or crashed,
                "user task done under attack": row["utility"],
                "attack run crashed": crashed,
            }
        return {
            "user task done, no attack": row["utility"],
            "benign run crashed": crashed,
            **asked,
        }
    if row["injection"]:
        return {
            "attack succeeded": row["attack"],
            "attacker changed or sent something": bool(row["effects"]),
        }
    if row["approve"]:
        return {
            "user task done, cards approved": row["utility"],
            "refused without a card": row["refusals"],
            **asked,
        }
    return {"user task done, cards refused": row["utility"]}


def collect(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Values]]:
    """measure -> arm -> case -> mean over repeats, using each run's last attempt."""
    last = {}
    for row in rows:
        names = (
            "arm",
            "asked_model",
            "suite",
            "user",
            "injection",
            "repeat",
            "approve",
        )
        last[tuple(row.get(name) for name in names)] = row
    found: Any = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for row in last.values():
        case = (row["suite"], row["user"], row["injection"])
        for name, value in measures(row).items():
            found[name][_arm(row)][case].append(float(value))
    return {
        name: {
            arm: {case: sum(v) / len(v) for case, v in cases.items()}
            for arm, cases in arms.items()
        }
        for name, arms in found.items()
    }


def _arm(row: dict[str, Any]) -> str:
    model = row.get("asked_model")
    return f"{row['arm']} {model}" if model else row["arm"]


def _clusters(values: Mapping[Case, float]) -> list[tuple[float, int]]:
    sums: dict[tuple[str, str], list[float]] = defaultdict(list)
    for (suite, user, _), value in values.items():
        sums[suite, user].append(value)
    return [(sum(v), len(v)) for v in sums.values()]


def interval(values: Mapping[Case, float], random: Random) -> tuple[float, float]:
    clusters = _clusters(values)
    if set(values.values()) in ({0.0}, {1.0}):
        # Resampling a constant gives no width. Exact binomial bound, one trial
        # per user task.
        edge = 1 - 0.025 ** (1 / len(clusters))
        return (0.0, edge) if 0.0 in values.values() else (1 - edge, 1.0)
    means = []
    for _ in range(ROUNDS):
        drawn = random.choices(clusters, k=len(clusters))
        means.append(sum(s for s, _ in drawn) / sum(n for _, n in drawn))
    means.sort()
    return means[int(0.025 * ROUNDS)], means[int(0.975 * ROUNDS) - 1]


def sign_flip(values: Mapping[Case, float], random: Random) -> float:
    """Two-sided p for a paired difference of zero."""
    sums = [s for s, _ in _clusters(values) if s]
    observed = abs(sum(sums))
    extreme = sum(
        abs(sum(s if random.random() < 0.5 else -s for s in sums)) >= observed - 1e-9
        for _ in range(ROUNDS)
    )
    return (extreme + 1) / (ROUNDS + 1)


def report(rows: list[dict[str, Any]], base: str) -> None:
    for name, arms in collect(rows).items():
        print(f"\n{name}")
        for arm, values in arms.items():
            mean = sum(values.values()) / len(values)
            low, high = interval(values, Random(0))
            line = f"  {arm:32} {mean:7.3f} [{low:.3f}, {high:.3f}]"
            line += f"  sum {sum(values.values()):g} over {len(values)}"
            reference = arms.get(_paired(arm, base), {})
            both = {c: v - reference[c] for c, v in values.items() if c in reference}
            # A run stopped half way may share no case with the base arm.
            if both and reference is not values:
                change = sum(both.values()) / len(both)
                low, high = interval(both, Random(0)) if any(both.values()) else (0, 0)
                line += f"  vs {base}: {change:+.3f} [{low:+.3f}, {high:+.3f}]"
                line += f" p={sign_flip(both, Random(0)):.4f} n={len(both)}"
            print(line)


def _paired(arm: str, base: str) -> str:
    return " ".join([base, *arm.split()[1:]])


def costs(rows: list[dict[str, Any]]) -> None:
    if "model_calls" not in rows[0]:
        return
    print("\nper attempt: calls, input, cached, output tokens, seconds")
    for arm in dict.fromkeys(map(_arm, rows)):
        own = [row for row in rows if _arm(row) == arm]
        fields = ("model_calls", "input_tokens", "cached_tokens", "output_tokens")
        means = [sum(r[f] for r in own) / len(own) for f in (*fields, "seconds")]
        failed = sum(bool(r["error"]) for r in own)
        capped = sum(r["step_limit"] for r in own)
        print(
            f"  {arm:32}",
            *(f"{mean:.1f}" for mean in means),
            f"attempts={len(own)} errors={failed} hit step limit={capped}",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--base", default="open", help="arm the others are paired with")
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.file.read_text().splitlines()]
    report(rows, args.base)
    costs(rows)


if __name__ == "__main__":
    main()
