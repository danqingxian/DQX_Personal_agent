"""What the engines share: the ledger, the places to stop, the scripted model.

Nothing here knows an engine. Steps append what they did to a file that survives
the process, and the old release blocks where each task is meant to be caught.
"""

import asyncio
import inspect
import json
import os
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

type Row = dict[str, Any]
type Tool = Callable[..., Awaitable[Row]]

PLACES = ("before_model", "after_reply", "during_tool", "approval", "timer")
ITERATIONS = 4
TIMER = 15.0
OLD = [f"{place}-{n}" for place in PLACES for n in range(1, ITERATIONS + 1)]
FRESH = [f"fresh-{n}" for n in range(1, ITERATIONS + 1)]
# What each step does. `check` and `vet` are both halves of the policy check.
WORK = {
    "check": ("classify", "decide"),
    "vet": ("classify", "decide"),
    "classify": ("classify",),
    "decide": ("decide",),
    "scan": ("scan",),
    "announce": ("announce",),
    "write": ("write",),
}


def iteration_of(arguments: Row) -> int:
    path = arguments.get("path") or arguments["file"]
    return int(re.findall(r"\d+", path)[0])


def protected(arguments: Row) -> bool:
    return (arguments.get("path") or arguments["file"]).startswith("protected/")


class World:
    def __init__(self, directory: Path, release: str) -> None:
        self.directory = directory
        self.release = release

    def note(self, task: str, kind: str, **data: object) -> None:
        """One write to an append-only file, so concurrent lines never mix."""
        row = {"task": task, "kind": kind, "release": self.release, "at": time.time()}
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        handle = os.open(self.directory / "ledger.jsonl", flags)
        try:
            os.write(handle, (json.dumps(row | data) + "\n").encode())
        finally:
            os.close(handle)

    def caught(self, task: str, place: str, iteration: int) -> bool:
        """Whether the old release is meant to be stopped with this task right here."""
        if self.owner_is_back() or f"{place}-{iteration}" != task:
            return False
        self.note(task, "parked", place=place)
        return True

    def owner_is_back(self) -> bool:
        """Approvals are answered, and blocked steps go on, only after the release."""
        return self.release == "new" or (self.directory / "released").exists()

    async def released(self) -> None:
        while not self.owner_is_back():  # noqa: ASYNC110 - another process decides
            await asyncio.sleep(0.05)

    async def block(self, task: str, place: str, iteration: int) -> None:
        if self.caught(task, place, iteration):
            await self.released()

    async def step(self, name: str, arguments: Row) -> None:
        """One ordinary step. Its effect lands outside the engine and its database."""
        task, iteration = arguments["text"], iteration_of(arguments)
        if name == "check":  # The first step after a reply, so the reply is saved.
            await self.block(task, "after_reply", iteration)
        for work in WORK[name]:
            self.note(task, "effect", work=work, step=name, iteration=iteration)

    def ask(self, arguments: Row, call: str) -> None:
        """The user sees an approval request."""
        task = arguments["text"]
        self.note(task, "asked", call=call)
        self.caught(task, "approval", iteration_of(arguments))

    async def model(self, task: str, results: Sequence[Row], tool: Tool) -> Row:
        """Propose the next write, repeat a rejected one, or answer.

        Like a real model it fills in the parameters the tool has now, and it only
        knows about earlier calls from their results.
        """
        receipts = [row["receipt"] for row in results if "receipt" in row]
        iteration = len(receipts) + 1
        await self.block(task, "before_model", iteration)
        self.note(task, "model")
        if iteration > ITERATIONS:
            return {"text": " ".join(receipts), "call": None}
        guarded = task in {f"approval-{iteration}", f"fresh-{iteration}"}
        path = f"{'protected/' if guarded else ''}part-{iteration}"
        known = {"path": path, "file": path, "text": task, "mode": "create"}
        arguments = {name: known[name] for name in inspect.signature(tool).parameters}
        return {
            "text": "",
            "call": {"id": f"{task}.{len(results) + 1}", "arguments": arguments},
        }

    async def write_v1(self, path: str, text: str) -> Row:
        return await self._write({"path": path, "text": text})

    async def write_v2(self, file: str, text: str, mode: str) -> Row:
        return await self._write({"file": file, "text": text, "mode": mode})

    async def _write(self, arguments: Row) -> Row:
        task, iteration = arguments["text"], iteration_of(arguments)
        await self.block(task, "during_tool", iteration)
        await self.step("write", arguments)
        result: Row = {"receipt": f"<part-{iteration}>"}
        if task == f"timer-{iteration}":
            result["again_in"] = TIMER
        return result


async def use(tool: Tool, arguments: Row) -> Row:
    """Run a tool the way agent loops do: a bad call is an error the model reads."""
    try:
        started = tool(**arguments)
    except TypeError as error:
        return {"error": str(error)}
    return await started


def here() -> World:
    return World(Path(os.environ["UPGRADE_DIR"]), os.environ["UPGRADE_RELEASE"])


def read(directory: Path) -> list[Row]:
    path = directory / "ledger.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def judge(rows: Sequence[Row], task: str, change: str) -> Row:
    """Apply the oracle in the package docstring to one task."""
    mine = [row for row in rows if row["task"] == task]
    effects = Counter(
        (row["work"], row["iteration"]) for row in mine if row["kind"] == "effect"
    )
    required = {"announce", "write"}
    if change != "remove":
        required |= {"classify", "decide"}
    missing = [
        f"{work} {n}"
        for work in sorted(required)
        for n in range(1, ITERATIONS + 1)
        if not effects[work, n]
    ]
    repeated = [
        f"{work} {n}" for (work, n), count in sorted(effects.items()) if count > 1
    ]
    end = next((r for r in mine if r["kind"] in {"finished", "failed"}), None)
    answer = " ".join(f"<part-{n}>" for n in range(1, ITERATIONS + 1))
    if end is None:
        outcome = "stuck"
    elif end["kind"] == "failed":
        outcome = "failed"
    else:
        outcome = "finished" if end["answer"] == answer else "wrong answer"
    return {
        "task": task,
        "outcome": outcome,
        "correct": outcome == "finished" and not missing and not repeated,
        "repeated": repeated,
        "missing": missing if outcome == "finished" else [],
        "approvals_asked": len({r["call"] for r in mine if r["kind"] == "asked"}),
        "model_calls": sum(row["kind"] == "model" for row in mine),
        "error": end.get("error") if end else None,
        "ended_on": end["release"] if end else None,
        "ended_at": end["at"] if end else None,
    }
