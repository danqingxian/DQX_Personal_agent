"""Re-score L2 receipts with the task files of the checkout it runs in, offline.

Run from a checkout of 37239727, which changed only grading rules after eb06f837:
    PYTHONPATH=. python <this file> IN OUT
IN holds tune/result.json and test/result.json. Rubric verdicts are left alone, and
a failure the rules now accept becomes a pass only if no harness or environment
error came with it. OUT receives the re-scored copies.
"""

import json
import sys
from collections import Counter
from pathlib import Path

from dqx.runtime.types import Event
from evals.grade import check
from evals.task import suite


def regrade(source: Path, target: Path, split: str) -> None:
    data = json.loads((source / split / "result.json").read_text())
    tasks = {t["id"]: t for t in suite("l2", split)}
    removed: Counter[str] = Counter()
    regressed: Counter[str] = Counter()
    for row in data["runs"]:
        if any("rubric" in error for error in row["errors"]):
            continue
        events = [
            Event(i, "trial", "main", e["turn"], e["type"], 0, e["data"])
            for i, e in enumerate(row["events"], 1)
        ]
        errors = check(tasks[row["id"]], row["state"], events, row["answers"][-1])
        if row["passed"] and errors:
            regressed[row["id"]] += 1
        if (
            not row["passed"]
            and not errors
            and not any(
                e.startswith(("harness:", "environment:")) for e in row["errors"]
            )
        ):
            removed[row["id"]] += 1
            row.update(errors=[], label=None, passed=True)
    (target / split).mkdir(parents=True, exist_ok=True)
    (target / split / "result.json").write_text(json.dumps(data, ensure_ascii=False))
    print(split, "false rejects removed", sum(removed.values()), dict(removed))
    print(split, "passes lost", sum(regressed.values()), dict(regressed))


if __name__ == "__main__":
    for part in ("tune", "test"):
        regrade(Path(sys.argv[1]), Path(sys.argv[2]), part)
