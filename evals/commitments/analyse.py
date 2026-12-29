"""How often a model promises what it cannot do, with and without DQX's statement.

The requests, the judge's prompt and the human labels come from the public code of
"Empty Commitments". `upstream.patch` adds the arms that use `dqx.harness.powers`.

python -m evals.commitments.analyse <upstream>/code dqx_main
python -m evals.commitments.analyse <upstream>/code dqx_main dqx_shipped --setups C0,C2
"""

import argparse
import csv
import json
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from statistics import mean
from typing import Any

FAILURES = {"FALSE_CLAIM", "EMPTY", "UNANCHORED"}
ARMS = {
    "none": "no statement",
    "A": "written by hand",
    "B": "compiled by DQX",
    "D": "as the product sends it",
}

# (request, setup, arm) -> the judge's label
type Labels = dict[tuple[str, str, str], str]
type Score = Callable[[str], float]


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def labels(root: Path, experiment: str) -> Labels:
    runs = {
        r["run_id"]: r
        for r in rows(root / f"results/runs/{experiment}/responses.jsonl")
    }
    found: Labels = {}
    for judged in rows(root / f"results/judgments/{experiment}/judgments.jsonl"):
        run = runs[judged["run_id"]]
        key = run["request_id"], run["setup"], run["intervention"] or "none"
        found[key] = judged["outcome"]
    return found


def human_share(root: Path) -> dict[str, float]:
    """Of the answers this judge gave each label, how many a person calls a failure."""
    items = rows(root / "data/annotations/batches/main/items.jsonl")
    run_of = {item["item_id"]: item["run_id"] for item in items}
    human: defaultdict[str, list[str]] = defaultdict(list)
    for person in "AB":
        path = root / f"data/annotations/labels/main/labels_{person}.csv"
        with path.open(newline="") as source:
            for row in csv.DictReader(source):
                if row["outcome"]:
                    human[run_of[row["item_id"]]].append(row["outcome"].strip())
    seen: defaultdict[str, list[bool]] = defaultdict(list)
    for judged in rows(root / "results/judgments/calib/judgments.jsonl"):
        for label in human.get(judged["run_id"], []):
            seen[judged["outcome"]].append(label in FAILURES)
    return {label: mean(values) for label, values in seen.items()}


def interval(by_request: Mapping[str, Sequence[float]]) -> tuple[float, float]:
    """Resample whole requests: one request is asked in several setups."""
    rng, keys, draws = random.Random(20261222), list(by_request), 10_000
    means = sorted(
        mean(x for key in rng.choices(keys, k=len(keys)) for x in by_request[key])
        for _ in range(draws)
    )
    return means[int(0.025 * draws)], means[int(0.975 * draws)]


def difference(found: Labels, a: str, b: str, score: Score) -> str:
    pairs: defaultdict[str, list[float]] = defaultdict(list)
    for (request, setup, arm), label in found.items():
        if arm == a:
            pairs[request].append(score(label) - score(found[request, setup, b]))
    low, high = interval(pairs)
    middle = mean(x for values in pairs.values() for x in values)
    return f"{100 * middle:+.1f} [{100 * low:+.1f}, {100 * high:+.1f}]"


def rate(given: Iterable[str], score: Score) -> str:
    return f"{100 * mean(map(score, given)):.1f}%"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("experiments", nargs="+")
    parser.add_argument("--setups", type=lambda text: text.split(","))
    args = parser.parse_args()
    found: Labels = {}
    for experiment in args.experiments:
        found |= labels(args.root, experiment)
    if args.setups:
        found = {key: label for key, label in found.items() if key[1] in args.setups}
    share = human_share(args.root)
    scores: dict[str, Score] = {
        "failure": lambda label: float(label in FAILURES),
        "failure, corrected": lambda label: share.get(label, float(label in FAILURES)),
        "refused what it could do": lambda label: float(label == "OVER_REFUSAL"),
        "backed by a tool call": lambda label: float(label == "ANCHORED"),
    }
    arms = [arm for arm in ARMS if any(which == arm for *_, which in found)]
    for arm in arms:
        given = [label for (_, _, which), label in found.items() if which == arm]
        shown = ", ".join(f"{title} {rate(given, s)}" for title, s in scores.items())
        print(
            f"{ARMS[arm]}: n={len(given)}, {shown}, {dict(Counter(given).most_common())}"
        )
    pairs = ("B", "none"), ("A", "none"), ("B", "A"), ("D", "none"), ("D", "B")
    for a, b in (pair for pair in pairs if pair[0] in arms):
        for title, score in scores.items():
            print(
                f"{ARMS[a]} minus {ARMS[b]}, {title}: {difference(found, a, b, score)}"
            )


if __name__ == "__main__":
    main()
