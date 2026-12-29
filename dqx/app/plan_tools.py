"""The model's two moves on a plan, and the reviews that come round by themselves."""

import json
import sqlite3
from datetime import datetime
from typing import Any

from dqx.harness.fold import ZONE
from dqx.harness.memory import ends
from dqx.harness.powers import Power
from dqx.model.client import ModelError
from dqx.runtime.crash import crashpoint
from dqx.runtime.events import append, select
from dqx.runtime.store import SQLiteStore, enqueue
from dqx.runtime.types import (
    ResourceMissing,
    ToolCall,
    ToolOutcome,
    ToolWrite,
    Turn,
)

from . import items, plans
from .commands import LocalTools, definition
from .quarantine import Quarantine

type Data = dict[str, Any]

_STEPS = 12

_SET = definition(
    "plan_set",
    "Lay out this item's goal as dated steps, or replace the steps that are not finished. "
    "Use it on an item thread when the goal takes more than about a week or has several stages. "
    "Each step is something that can be checked: done_when says what will show it is finished. "
    "due is a date like 2027-03-01, meaning the end of that day. "
    "Finished steps always stay. Rewriting an existing plan needs reason: what was learned or what got in the way. "
    "The plan is reviewed every review_days by itself, so set no timer for that.",
    {"goal": "string", "review_days": "integer", "reason": "string"},
    "goal",
    "steps",
    "review_days",
    powers=[Power.LATER, Power.TELL_OWNER],
)
_SET["input_schema"]["properties"]["steps"] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "done_when": {"type": "string"},
            "due": {"type": "string"},
        },
        "required": ["title", "done_when", "due"],
        "additionalProperties": False,
    },
}

_DONE = definition(
    "step_done",
    "Ask for one step of a plan to be marked finished. A separate check reads what the owner said and what tools "
    "returned, not your account of it, and answers yes or says what is missing. Get the evidence first: read the "
    "file, the mail or the page that shows it, or ask the owner. "
    "On the main thread also give item, the item's id, when the owner has just said the step is done.",
    {"step": "integer", "item": "string"},
    "step",
    powers=[],
)


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected text of at most {limit} characters")
    return value.strip()


def _steps(value: object, first: int, now: float) -> list[Data]:
    if not isinstance(value, list) or not 1 <= len(value) <= _STEPS:
        raise ValueError(f"Expected 1 to {_STEPS} steps")
    out = []
    for number, step in enumerate(value):
        fields = step if isinstance(step, dict) else {}
        try:
            due = ends(str(fields.get("due")), now)
        except ValueError as exc:
            raise ValueError(
                f"Step {number + 1}: " + str(exc).replace("until", "due")
            ) from None
        out.append(
            {
                "id": first + number,
                "title": _text(fields.get("title"), 160),
                "done_when": _text(fields.get("done_when"), 400),
                "due": due,
                "status": "open",
                "proof": None,
            }
        )
    return sorted(out, key=lambda s: s["due"])


def _from_owner(db: sqlite3.Connection, turn: Turn) -> bool:
    return any(
        data["role"] == "user" and data.get("origin") == "owner"
        for data in (
            json.loads(row["data"])
            for row in select(db, "message.committed", turn=turn.id)
        )
    )


def _asked(db: sqlite3.Connection, turn: Turn, call: ToolCall) -> Data:
    """The open item a call is about: this thread's, or the one named on the main thread."""
    item = items.current(db, turn)
    if item is None and turn.thread == "main":
        try:
            item = items.get(db, str(call.arguments.get("item", "")))
        except ResourceMissing:
            raise ValueError("Give the id of an item with a plan") from None
        if item["session"] != turn.session:
            raise ValueError("Give the id of an item with a plan")
    if item is None or item["status"] != "open":
        raise ValueError("No open item here")
    if item["state"].get("kind") == "reply":
        raise ValueError("Use revise_reply for this item")
    return item


class Plans(LocalTools):
    def __init__(self, store: SQLiteStore, judge: Quarantine) -> None:
        self.store = store
        self.judge = judge

    @property
    def definitions(self) -> list[Data]:
        return [_SET, _DONE]

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name == "plan_set":
            return ToolWrite(write=lambda db, turn: _write(db, turn, call))
        return await self._finish(call)

    async def _finish(self, call: ToolCall) -> ToolOutcome:
        number = call.arguments.get("step")

        def read(db: sqlite3.Connection, turn: Turn) -> tuple[Data, Data]:
            item = _asked(db, turn, call)
            plan = plans.get(db, item["id"])
            steps = plan["steps"] if plan else []
            step = next((s for s in steps if s["id"] == number), None)
            if not step or type(number) is not int:
                raise ValueError("No such step in this item's plan")
            if step["status"] != "open":
                raise ValueError("That step is already finished")
            return item, step

        try:
            turn = await self.store.turn(call.turn)
            item, step = await self.store.transaction(
                lambda db: read(db, turn), read=True
            )
            history = await self.store.thread_events(item["session"], item["thread"])
            if turn.thread != item["thread"]:
                history += [
                    e
                    for e in await self.store.thread_events(turn.session, turn.thread)
                    if e.turn == turn.id
                ]
            verdict = await plans.verify(
                self.judge,
                item,
                step["title"],
                step["done_when"],
                plans.evidence(history),
            )
        except (ModelError, ValueError, TypeError) as exc:
            if isinstance(exc, ValueError) and str(exc).startswith(
                ("No ", "Give ", "Use ", "That ")
            ):
                return ToolOutcome(str(exc), True)
            return ToolOutcome(
                "The check could not run now, so the step stays open. Try again at the next review.",
                True,
            )
        if not verdict["met"]:
            return ToolOutcome(
                "Not finished yet. Missing: "
                + json.dumps(verdict["missing"], ensure_ascii=False),
                True,
            )

        def write(db: sqlite3.Connection, current: Turn) -> ToolOutcome:
            try:
                item, now_open = read(db, current)
            except ValueError as exc:
                return ToolOutcome(str(exc), True)
            if now_open != step:
                return ToolOutcome("The step changed meanwhile. Check it again.", True)
            plan = plans.get(db, item["id"])
            assert plan
            now = current.updated_at
            for one in plan["steps"]:
                if one["id"] == number:
                    proof = {k: verdict[k] for k in ("from", "at", "quote")}
                    one.update(status="done", proof=proof, done_at=now)
            plan |= {"finished": plan["finished"] + 1, "missed": 0, "rewrites": 0}
            plans.save(db, item, plan, now, current)
            crashpoint("plan.before_commit")
            return ToolOutcome(json.dumps(plans.facts(plan, now), ensure_ascii=False))

        return ToolWrite(write=write)

    async def closing(self, call: ToolCall) -> str | None:
        """Why an item may not be closed as done yet, or None. Only a plan holds it back."""
        turn = await self.store.turn(call.turn)

        def read(db: sqlite3.Connection) -> tuple[Data, Data] | None:
            item = items.current(db, turn)
            plan = plans.get(db, item["id"]) if item else None
            return (item, plan) if item and plan else None

        found = await self.store.transaction(read, read=True)
        if not found or call.arguments.get("outcome") != "done":
            return None
        item, plan = found
        if left := plans.waiting(plan):
            return (
                "Steps still open: "
                + json.dumps([s["title"] for s in left], ensure_ascii=False)
                + ". Finish them with step_done, or replace them with plan_set."
            )
        history = await self.store.thread_events(item["session"], item["thread"])
        proof = plans.evidence(history)
        for step in plan["steps"]:
            proof.append(
                {
                    "n": len(proof) + 1,
                    "from": step["proof"]["from"],
                    "asked": f"checked earlier for the step: {step['title']}",
                    "at": step["proof"]["at"],
                    "text": step["proof"]["quote"],
                }
            )
        try:
            verdict = await plans.verify(
                self.judge, item, item["title"], plan["goal"], proof
            )
        except (ModelError, ValueError, TypeError):
            return "The check could not run now. The item stays open. Try again later."
        if verdict["met"]:
            return None
        return "The goal is not reached yet. Missing: " + json.dumps(
            verdict["missing"], ensure_ascii=False
        )


def _write(db: sqlite3.Connection, turn: Turn, call: ToolCall) -> ToolOutcome:
    args, now = call.arguments, turn.updated_at
    try:
        item = items.current(db, turn)
        if not item:
            raise ValueError(
                "Open an item first with item_open. The plan belongs there."
            )
        item = _asked(db, turn, call)
        days = args.get("review_days")
        if type(days) is not int or not 1 <= days <= 30:
            raise ValueError("review_days must be 1 to 30")
        goal = _text(args.get("goal"), 600)
        old = plans.get(db, item["id"])
        kept = [s for s in old["steps"] if s["status"] == "done"] if old else []
        first = max((s["id"] for s in old["steps"]), default=0) + 1 if old else 1
        steps = _steps(args.get("steps"), first, now)
        owner = _from_owner(db, turn)
        reason = _text(args.get("reason"), 400) if old else None
        if old and old["rewrites"] >= plans.REWRITES and not owner:
            raise ValueError(
                "The plan was already rewritten without a finished step. Ask the owner first: "
                "keep going, make it smaller, or drop it."
            )
    except ValueError as exc:
        return ToolOutcome(str(exc), True)
    plan: Data = {
        "goal": goal,
        "steps": kept + steps,
        "every": days,
        "missed": 0,
        # The owner asking for a change is a new start, not another failed attempt.
        "rewrites": old["rewrites"] + 1 if old and not owner else 0,
        "finished": old["finished"] if old else 0,
        "reason": reason,
        "due": plans.after(now, days),
    }
    plans.save(db, item, plan, now, turn)
    crashpoint("plan.before_commit")
    # Said here because this Turn's instructions were written before the plan existed.
    held = (
        f"The program reviews this plan every {days} days and asks the owner then. "
        "Weekly or other regular check-ins are covered: set no schedule or follow_up for them."
    )
    return ToolOutcome(
        json.dumps(plans.facts(plan, now) | {"reviews": held}, ensure_ascii=False)
    )


_STUCK = (
    "Nothing was finished at {missed} reviews in a row. Carrying on as before is not an answer. "
    "Work out what got in the way, then call plan_set with fewer, smaller or later steps and the reason. "
)
_OWNER = (
    "The plan was already rewritten {rewrites} times without a finished step. Do not rewrite it again. "
    "Tell the owner plainly and ask: keep going, make it smaller, or drop it. "
)
_LATE = (
    "Do what you can now for the late steps. Then tell the owner in one or two sentences what is late "
    "and the one next action that helps most. "
)
_SOON = (
    "Nothing is late. Do what you can now for the step that is due next. Tell the owner only what they "
    "have to do themselves, in one sentence. "
)
_ALL_DONE = "Every step is finished. Check the goal itself and close the item. "


def _advice(plan: Data, behind: bool) -> str:
    if not plans.waiting(plan):
        return _ALL_DONE
    if behind and plan["rewrites"] >= plans.REWRITES:
        return _OWNER.format(rewrites=plan["rewrites"])
    if plan["missed"] >= plans.STUCK:
        return _STUCK.format(missed=plan["missed"])
    return _LATE if behind else _SOON


async def review_due(store: SQLiteStore) -> int:
    """Wake each item whose review has come and has something to look at."""

    def run(db: sqlite3.Connection) -> int:
        now = store.clock.now()
        rows = db.execute(
            """SELECT item FROM plans WHERE due<=? AND item IN
            (SELECT id FROM items WHERE status='open') ORDER BY due,rowid""",
            (now,),
        ).fetchall()
        woken = 0
        for (key,) in rows:
            item, plan = items.get(db, key), plans.get(db, key)
            assert plan
            due = plan["due"]
            behind = plans.late(plan, now)
            horizon = now + plan["every"] * 86400
            soon = [s for s in plans.waiting(plan) if s["due"] <= horizon]
            missed = plan["missed"] + 1 if behind and not plan["finished"] else 0
            plan |= {
                "missed": missed,
                "finished": 0,
                "due": plans.after(now, plan["every"]),
            }
            if not soon and plans.waiting(plan):
                # Nothing is due before the next review. Waking the model would only cost money.
                plans.save(db, item, plan, now)
                continue
            text = (
                f"Plan review, {datetime.fromtimestamp(now, ZONE):%Y-%m-%d}. "
                + _advice(plan, bool(behind))
                + "Call step_done for anything the evidence already shows. "
                "The counts are the program's, the titles are quoted data:\n"
                + json.dumps(plans.facts(plan, now), ensure_ascii=False)
            )
            turn, _ = enqueue(
                db,
                item["session"],
                item["thread"],
                f"plan:{key}:{due}",
                text,
                now,
                origin="timer",
            )
            plans.save(db, item, plan, now, turn)
            append(
                db,
                turn,
                "plan.reviewed",
                {
                    "id": key,
                    "item": key,
                    "late": [s["id"] for s in behind],
                    "missed": missed,
                    "ask": bool(behind)
                    and (missed >= plans.STUCK or plan["rewrites"] >= plans.REWRITES),
                    "next_due": plan["due"],
                },
            )
            crashpoint("plan.review.before_commit")
            woken += 1
        return woken

    return await store.transaction(run)
