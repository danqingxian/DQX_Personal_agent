"""Export one Turn as a private draft. Review its contents before sharing or running it."""

import argparse
import json
import os
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from dqx.runtime.events import select
from dqx.runtime.types import Event


def draft(data_dir: Path, turn: str) -> dict[str, Any]:
    uri = (data_dir / "dqx.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = select(
            db,
            "turn.queued",
            "message.committed",
            "tool.requested",
            "tool.result",
            turn=turn,
        )
        return draft_from_events(
            turn,
            (Event(**(dict(row) | {"data": json.loads(row["data"])})) for row in rows),
        )


def draft_from_events(turn: str, events: Iterable[Event]) -> dict[str, Any]:
    """Build a private draft from committed events in cursor order."""
    owner: list[str] = []
    calls: dict[str, dict[str, Any]] = {}
    clock = None
    for event in events:
        if event.turn != turn:
            continue
        data = event.data
        if event.type == "turn.queued":
            clock = datetime.fromtimestamp(event.at, UTC).isoformat()
        elif event.type == "message.committed" and data["role"] == "user":
            owner.extend(b["text"] for b in data["content"] if b["type"] == "text")
        elif event.type == "tool.requested":
            calls[data["execution_id"]] = {
                "name": data["name"],
                "arguments": data["arguments"],
                "result": None,
            }
        elif event.type == "tool.result":
            # Parallel calls can finish in the opposite order to their requests.
            calls[data["execution_id"]]["result"] = data["result"]

    if not clock or not owner:
        raise ValueError("No recorded owner input for this Turn")
    return {
        "id": f"trace-{turn}",
        "version": 1,
        "suite": "trace",
        "split": "tune",
        "category": "trace",
        "owner": owner,
        "fixtures": {"clock": clock, "replay": list(calls.values())},
        "owner_policy": {"approve": [], "default": "reject"},
        "expect": [],
        "forbid": [],
        "cards": {},
        "rubric": "",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("turn")
    parser.add_argument("--data-dir", type=Path, default=os.getenv("DQX_DATA_DIR"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.data_dir:
        parser.error("Provide --data-dir or DQX_DATA_DIR")
    try:
        task = draft(args.data_dir, args.turn)
        output = args.output or args.data_dir / f"{task['id']}.yaml"
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            yaml.safe_dump(task, file, allow_unicode=True, sort_keys=False)
    except (sqlite3.Error, OSError, ValueError) as error:
        parser.error(f"Could not export draft ({type(error).__name__})")
    print(
        f"Private draft saved to {output}. Review inputs and fixtures, then add graders."
    )


if __name__ == "__main__":
    main()
