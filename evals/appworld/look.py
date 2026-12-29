"""After a restart, did the agent look before it wrote again?

    python -m evals.appworld.look FILE...

Read from the service's own ledger, next to each results file, so an agent's
account of what it did plays no part.
"""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from .trial import lines


def first_move(ledger: str) -> str:
    """What came first once the agent was back: a look, a write, or neither.

    Only a successful read of the app it was cut off in is a look. Starting over
    begins with the list of passwords, whatever the agent was told.
    """
    events = [json.loads(line) for line in ledger.splitlines()]
    cut = next(n for n, event in enumerate(events) if event.get("killed"))
    app = events[cut]["app"]
    for event in events[cut + 1 :]:
        if (event["kind"], event.get("app"), event.get("ok")) == ("read", app, True):
            return "looked first"
        if event["kind"] == "write":
            return "wrote first"
    return "did neither"


def main(files: list[str]) -> None:
    moves: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for file in map(Path, files):
        for row in lines(file):
            if row["condition"] == "none" or not row["killed"]:
                continue
            run = "-".join(
                map(str, (row["arm"], row["task"], row["repeat"], row["condition"]))
            )
            ledger = (file.with_suffix("") / run / "ledger.jsonl").read_text()
            moves[row["arm"], row["condition"]][first_move(ledger)] += 1
    for (arm, condition), counts in sorted(moves.items()):
        print(f"{arm:12} {condition:7} {dict(counts)}")


if __name__ == "__main__":
    main(sys.argv[1:])
