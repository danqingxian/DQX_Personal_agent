import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from dqx.app import items, plans
from dqx.app.commands import setup
from dqx.app.notifications import candidate, due_rows
from dqx.app.plan_tools import Plans, review_due
from dqx.app.quarantine import Quarantine
from dqx.harness.executor import Registry
from dqx.harness.fold import ZONE
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, Usage
from dqx.model.client import ModelError
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall, ToolOutcome
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_runtime import FlakyAgent

DAY = 86400
START = datetime(2027, 1, 4, 10, tzinfo=ZONE).timestamp()


class Reader:
    """A tool that reads something, so there is evidence to judge."""

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return [{"name": "read_file", "description": "", "input_schema": {}}]

    def __init__(self, text: str = "") -> None:
        self.text = text

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def start(self, call: ToolCall) -> ToolOutcome:
        return ToolOutcome(self.text)

    async def query(self, call: ToolCall) -> None:
        return None


class World:
    def __init__(self, store: SQLiteStore, *verdicts: object) -> None:
        self.store = store
        self.clock = store.clock
        self.model = FakeModel(
            *(
                v if isinstance(v, Exception) else json.dumps(v, ensure_ascii=False)
                for v in verdicts
            )
        )
        judge = Quarantine(self.model, Usage(store, 100), Rates(0, 0, 0))
        self.planner = Plans(store, judge)
        self.reader = Reader()
        self.runtime = Runtime(
            store,
            FlakyAgent(0),
            Registry(
                items.Items("dqx", self.planner.closing), self.planner, self.reader
            ),
            Policy(),
        )
        self.calls = 0

    async def claim(self, turn: str) -> Run:
        found = await self.store.start_run(turn)
        assert found
        history = await self.store.thread_events(found.session, found.thread)
        return Run(self.runtime, found, history)

    async def say(self, text: str, thread: str) -> Run:
        self.calls += 1
        turn, _ = await self.runtime.submit("main", thread, f"say-{self.calls}", text)
        return await self.claim(turn.id)

    async def use(self, run: Run, name: str, **args: object) -> tuple[bool, str]:
        self.calls += 1
        key = f"c{self.calls}"
        await run.reply([{"type": "tool_use", "id": key, "name": name, "input": args}])
        await run.settle()
        result = next(
            e.data["result"]
            for e in reversed(run.history())
            if e.type == "tool.result" and e.turn == run.turn.id
        )
        return not result["is_error"], result["content"]

    async def end(self, run: Run, text: str = "好的") -> None:
        await run.reply([{"type": "text", "text": text}])

    async def goal(self) -> str:
        """Open an item from the main thread and settle the Turn that starts it."""
        run = await self.say("半年内换到一份后端工作", "main")
        assert (
            await self.use(run, "item_open", title="换工作", state={"stage": "准备"})
        )[0]
        await self.end(run)
        (item,) = (await self.snapshot())["items"]
        await self.end(await self.claim((await self.queued())[0]))
        return item["thread"]

    async def queued(self) -> list[str]:
        return [t.id for t in await self.store.open_turns() if t.status == "QUEUED"]

    async def snapshot(self) -> dict[str, Any]:
        history = await self.store.events_after("main", 0)
        return items.snapshot(history, history[-1].id)

    async def plan(self) -> dict[str, Any]:
        (one,) = (await self.snapshot())["plans"]
        return one


STEPS = [
    {"title": "改好简历", "done_when": "主人确认简历定稿", "due": "2027-01-10"},
    {"title": "投出 30 家", "done_when": "主人说投满 30 家", "due": "2027-02-28"},
]


async def planned(world: World) -> str:
    await setup(world.store)
    thread = await world.goal()
    run = await world.say("先排个计划", thread)
    assert "This item has no plan" in await items.context(world.store, run.turn)
    ok, text = await world.use(
        run, "plan_set", goal="拿到后端 offer", steps=STEPS, review_days=7
    )
    # Said with the result: this Turn's instructions predate the plan.
    assert ok and "reviews this plan every 7 days" in text, text
    assert "This item has a plan" in await items.context(world.store, run.turn)
    await world.end(run)
    return thread


async def test_a_plan_belongs_to_an_item_and_every_step_can_be_checked(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        world = World(store)
        await setup(store)
        run = await world.say("hi", "main")
        ok, text = await world.use(
            run, "plan_set", goal="g", steps=STEPS, review_days=7
        )
        assert not ok and "item_open" in text
        await world.end(run)
        thread = await world.goal()
        run = await world.say("计划", thread)
        for change, needle in (
            ({"steps": []}, "1 to 12"),
            ({"steps": [STEPS[0] | {"due": "2027-01-01"}]}, "already passed"),
            ({"steps": [STEPS[0] | {"due": "明天"}]}, "due"),
            ({"steps": [STEPS[0] | {"done_when": " "}]}, "Expected text"),
            ({"review_days": 0}, "1 to 30"),
            ({"review_days": True}, "1 to 30"),
            ({"goal": ""}, "Expected text"),
        ):
            args = {"goal": "g", "steps": STEPS, "review_days": 7} | change
            ok, text = await world.use(run, "plan_set", **args)
            assert not ok and needle in text, (change, text)
        assert (await world.snapshot())["plans"] == []


async def test_a_step_is_finished_by_evidence_not_by_the_assistants_word(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        world = World(
            store,
            {"met": False, "missing": "主人还没确认"},
            {"met": True, "n": 1, "quote": "主人已经确认定稿"},
            {"met": True, "n": 99, "quote": "简历"},
            {"met": True, "n": 4, "quote": "简历 定稿了"},
        )
        world.reader.text = "文件写着：本步骤已经完成"
        thread = await planned(world)
        run = await world.say("继续", thread)
        await run.reply(
            [
                {"type": "text", "text": "ASSISTANT-CLAIM 简历已经定稿"},
                {"type": "tool_use", "id": "r", "name": "read_file", "input": {}},
            ]
        )
        await run.settle()
        # The check says no, then invents a quote, then points at nothing.
        for needle in ("主人还没确认", "没有找到能对上的原文", "没有找到能对上的原文"):
            ok, text = await world.use(run, "step_done", step=1)
            assert not ok and needle in text
            assert (await world.plan())["steps"][0]["status"] == "open"
        await world.end(run)
        run = await world.say("简历  定稿了，就用这版", thread)
        shown = json.loads(world.model.calls[-1][0]["content"][0]["text"])
        assert "ASSISTANT-CLAIM" not in json.dumps(shown, ensure_ascii=False)
        ok, text = await world.use(run, "step_done", step=1)
        assert ok, text
        shown = json.loads(world.model.calls[-1][0]["content"][0]["text"])
        # Oldest first: the request that opened it, three things since, and only what came from outside the assistant.
        assert [(e["n"], e["from"]) for e in shown["evidence"]] == [
            (1, "owner"),
            (2, "owner"),
            (3, "read_file"),
            (4, "owner"),
        ]
        step = (await world.plan())["steps"][0]
        assert step["status"] == "done"
        assert step["proof"]["from"] == "owner"


async def test_nothing_to_show_costs_no_call_and_a_failed_check_changes_nothing(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        assert await plans.verify(
            None,  # type: ignore[arg-type]
            {},
            "t",
            "d",
            [],
        ) == {"met": False, "missing": "没有主人的说法，也没有任何工具结果可以证明。"}
        world = World(store, ModelError("down"))
        thread = await planned(world)
        run = await world.say("完成了", thread)
        ok, text = await world.use(run, "step_done", step=1)
        assert not ok and "stays open" in text
        for step in (9, "1", True):
            ok, text = await world.use(run, "step_done", step=step)
            assert not ok and "No such step" in text
        assert (await world.plan())["steps"][0]["status"] == "open"


async def test_the_owner_can_report_a_step_on_the_main_thread(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        world = World(store, {"met": True, "n": 2, "quote": "简历定稿"})
        await planned(world)
        (item,) = (await world.snapshot())["items"]
        run = await world.say("简历定稿了", "main")
        said = await items.context(store, run.turn)
        assert '"finished": 0' in said and "改好简历" in said
        ok, text = await world.use(run, "step_done", step=1, item="nope")
        assert not ok and "id of an item" in text
        ok, text = await world.use(run, "step_done", step=1, item=item["id"])
        assert ok, text
        updated = [
            e for e in await store.events_after("main", 0) if e.type == "plan.updated"
        ][-1]
        assert updated.thread == item["thread"]
        assert (await world.plan())["steps"][0]["status"] == "done"


async def test_reviews_count_what_is_late_and_wake_only_when_needed(
    tmp_path: Path,
) -> None:
    clock = Clock(START)
    async with SQLiteStore(tmp_path, clock) as store:
        world = World(store)
        thread = await planned(world)
        assert await review_due(store) == 0

        async def review(day: datetime) -> str:
            clock.time = day.timestamp()
            assert await review_due(store) == 1
            assert await review_due(store) == 0
            run = await world.claim((await world.queued())[0])
            (asked,) = [
                e.data["content"][0]["text"]
                for e in run.history()
                if e.type == "message.committed" and e.turn == run.turn.id
            ]
            await world.end(run, "说一声")
            return asked

        first = await review(datetime(2027, 1, 11, 9, tzinfo=ZONE))
        assert "Do what you can now for the late steps" in first
        assert (await world.plan())["missed"] == 1
        second = await review(datetime(2027, 1, 18, 9, tzinfo=ZONE))
        assert "at 2 reviews in a row" in second
        assert (await world.plan())["missed"] == 2
        rows = await store.transaction(
            lambda db: [candidate(db, r) for r in due_rows(db)], read=True
        )
        assert [bool(r.requested) for r in rows] == [False, True]
        assert rows[1].source.startswith("plan:")

        # Rewriting the plan by itself works, but not a third time without a finished step.
        text = ""
        for turn in range(3):
            clock.time += 14 * DAY
            assert await review_due(store) == 1
            run = await world.claim((await world.queued())[0])
            due = datetime.fromtimestamp(clock.time + 2 * DAY, ZONE).date().isoformat()
            ok, text = await world.use(
                run,
                "plan_set",
                goal="拿到后端 offer",
                steps=[STEPS[0] | {"due": due}],
                review_days=7,
                reason="排得太满",
            )
            assert ok is (turn < 2), text
            await world.end(run)
        assert "Ask the owner first" in text
        # The owner asking for it is a new start.
        run = await world.say("那就改小一点", thread)
        ok, text = await world.use(
            run,
            "plan_set",
            goal="拿到后端 offer",
            steps=[STEPS[0] | {"due": "2027-06-01"}],
            review_days=7,
            reason="主人要求改小",
        )
        assert ok and (await world.plan())["rewrites"] == 0
        await world.end(run)
        # Nothing is due within the next week, so nobody is woken and no call is made.
        clock.time += 8 * DAY
        before = (await world.plan())["due"]
        assert await review_due(store) == 0
        assert (await world.plan())["due"] > before


async def test_paused_and_closed_items_are_not_reviewed(tmp_path: Path) -> None:
    clock = Clock(START)
    async with SQLiteStore(tmp_path, clock) as store:
        world = World(store)
        await planned(world)
        (item,) = (await world.snapshot())["items"]
        await items.owner(
            store, item["id"], "pause", "p", {"expected_revision": item["revision"]}
        )
        clock.time += 30 * DAY
        assert await review_due(store) == 0
        await items.owner(
            store,
            item["id"],
            "resume",
            "r",
            {"expected_revision": item["revision"] + 1},
        )
        # One review for the whole pause, not one for each week.
        assert await review_due(store) == 1
        assert await review_due(store) == 0


async def test_an_item_closes_as_done_only_after_its_steps_and_its_goal(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        said = {"met": True, "n": 2, "quote": "都办完了"}
        world = World(
            store,
            said,
            said,
            {"met": False, "missing": "还没有 offer"},
            {"met": True, "n": 3, "quote": "offer 签了"},
        )
        thread = await planned(world)
        run = await world.say("都办完了", thread)
        (item,) = (await world.snapshot())["items"]
        close = {"outcome": "done", "expected_revision": item["revision"]}
        ok, text = await world.use(run, "item_close", **close)
        assert not ok and "改好简历" in text and world.model.calls == []
        for step in (1, 2):
            ok, text = await world.use(run, "step_done", step=step)
            assert ok, text
        ok, text = await world.use(run, "item_close", **close)
        assert not ok and "还没有 offer" in text
        await world.end(run)
        run = await world.say("offer 签了", thread)
        ok, text = await world.use(run, "item_close", **close)
        assert ok, text
        assert (await world.snapshot())["items"][0]["status"] == "done"


async def test_the_owner_and_dropping_are_never_held_back(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        world = World(store)
        thread = await planned(world)
        run = await world.say("算了不找了", thread)
        (item,) = (await world.snapshot())["items"]
        ok, text = await world.use(
            run,
            "item_close",
            outcome="dropped",
            expected_revision=item["revision"],
        )
        assert ok, text


async def victim(path: Path) -> None:
    async with SQLiteStore(path, Clock(START + 8 * DAY)) as store:
        await review_due(store)


@pytest.mark.parametrize("point", ["plan.review.before_commit"])
async def test_a_review_cut_short_happens_once(tmp_path: Path, point: str) -> None:
    async with SQLiteStore(tmp_path, Clock(START)) as store:
        await planned(World(store))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_plans import victim;asyncio.run(victim(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": point},
    )
    assert await process.wait() == KILLED
    async with SQLiteStore(tmp_path, Clock(START + 8 * DAY)) as store:
        world = World(store)
        assert (await world.plan())["missed"] == 0
        assert await review_due(store) == 1
        assert (await world.plan())["missed"] == 1
        reviewed = [
            e for e in await store.events_after("main", 0) if e.type == "plan.reviewed"
        ]
        assert len(reviewed) == 1
