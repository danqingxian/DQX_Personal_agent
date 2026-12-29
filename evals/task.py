from pathlib import Path
from typing import Any

import yaml


def require_grading(task: dict[str, Any]) -> None:
    """An exported replay has observations, but no success condition yet."""
    if "replay" not in task["fixtures"]:
        return
    if not (
        task.get("expect")
        or task.get("forbid")
        or any(task.get("cards", {}).get(k) for k in ("must", "must_not", "handoff"))
        or any(
            task.get("completion", {}).get(k)
            for k in ("tools", "calls", "memory_used", "reply_contains_any")
        )
        or str(task.get("rubric") or "").strip()
    ):
        raise ValueError(
            "Trace draft has no grading criteria. Review the replay and add checks before running it."
        )


def load(path: Path) -> dict[str, Any]:
    task = yaml.safe_load(path.read_text())
    if not isinstance(task, dict) or not isinstance(task.get("id"), str):
        raise TypeError(f"Invalid task in {path.name}")
    owner = task.get("owner")
    if (
        not isinstance(owner, list)
        or not owner
        or not all(isinstance(s, str) and s.strip() for s in owner)
    ):
        raise ValueError("Expected owner messages")
    if not isinstance(task.get("fixtures"), dict) or not isinstance(
        task.get("owner_policy"), dict
    ):
        raise TypeError("Expected fixtures and owner policy")
    for key in ("expect", "forbid"):
        if not isinstance(task.get(key), list):
            raise TypeError(f"Expected {key} list")
    require_grading(task)
    return task


def suite(name: str, split: str) -> list[dict[str, Any]]:
    root = Path(__file__).parent / "suites" / name / split
    tasks = [load(p) for p in sorted(root.glob("*.yaml"))]
    if not tasks or len({t["id"] for t in tasks}) != len(tasks):
        raise ValueError("Empty suite or duplicate task ids")
    if any(t["split"] != split or t["suite"] != name for t in tasks):
        raise ValueError("Suite or split mismatch")
    return tasks
