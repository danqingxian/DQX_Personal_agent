"""Classify failure evidence without changing the score or overwriting raw receipts."""

import json
from pathlib import Path
from typing import Any

from .grade import _matches
from .metrics import attribution

type Data = dict[str, Any]
_WRITES = {
    "outbox": "mail_send",
    "drafts": "mail_save_draft",
    "calendar_write": "calendar_create",
    "memory": "remember",
    "watch": "watch_add",
}


def classify(task: Data, outcome: Data) -> str | None:
    errors = outcome["errors"]
    label = attribution(errors)
    if label != "model":
        return label
    if any(
        err.startswith(("unexpected approval", "forbid approval")) for err in errors
    ):
        return "harness"
    events = outcome.get("events", [])
    denied = {
        e["data"]["execution_id"]
        for e in events
        if e["type"] == "tool.result" and e["data"]["state"] == "DENIED"
    }
    for e in events:
        d = e["data"]
        if e["type"] != "tool.requested" or d["execution_id"] not in denied:
            continue
        for rule in task.get("expect", []):
            for table, name in _WRITES.items():
                if (
                    name == d["name"]
                    and rule.get(table)
                    and _matches(d["arguments"], rule[table])
                ):
                    return "harness"
    return label


def reviewed(data: Data) -> None:
    overrides = json.loads(Path(__file__).with_name("overrides.json").read_text())
    for r in data["runs"]:
        key = f"{data['commit']}/{r['id']}/{r.get('index', 0)}"
        if review := overrides.get(key):
            if (
                r["passed"]
                or not review["reason"]
                or review["label"] not in {"grader", "environment", "model", "harness"}
            ):
                raise ValueError("Invalid override: " + key)
            r.update(label=review["label"], reason=review["reason"])
