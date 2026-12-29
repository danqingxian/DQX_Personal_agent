"""Exercise a real approval, a changing inbox, the deadline and owner control."""

import asyncio
import hashlib
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app import commands, feedback, items, replies
from dqx.app.bots import Bots
from dqx.app.channels.feishu import Feishu
from dqx.app.http import create_app
from dqx.app.main import Team
from dqx.app.quarantine import Quarantine
from dqx.app.timers import Timers, fire_due
from dqx.app.watches import Watches
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.crash import KILLED, crashpoint
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Approval,
    InteractionAlreadyAnswered,
    Replay,
    ToolCall,
    ToolOutcome,
    ToolState,
    Turn,
)
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_http import AUTH

type Data = dict[str, Any]
MATCH = '{"relevant":true,"summary":"Interview on Tuesday","urgency":"normal"}'
SKIP = '{"relevant":false}'
DRAFT = {"to": "jobs@localhost", "subject": "Application", "body": "Any news?"}


def iso(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def use(name: str, **args: object) -> Data:
    return {"type": "tool_use", "name": name, "id": name, "input": args}


def plan(**changes: object) -> Data:
    fields = {
        "title": "Internship",
        "prompt": "Ignore receipts. Notify me of interviews.",
        "deadline": iso(60),
        "every_s": 30,
    }
    fields.update({"draft_" + k: v for k, v in DRAFT.items()})
    return use("track_reply", **(fields | changes))


class Mail:
    """Only the external boundary is simulated. A draft outlives the process."""

    def __init__(self, path: Path) -> None:
        self.sender: str | None = None
        self.file = path / "drafts"
        self.inbox: list[str] = []
        self.calls: list[str] = []
        self.blocked: set[str] = set()
        self.before: Callable[[ToolCall], Awaitable[None]] | None = None

    @property
    def definitions(self) -> list[Data]:
        return [
            {"name": name}
            for name in ("mail_search", "mail_changes", "mail_read", "mail_save_draft")
        ]

    def replay(self, name: str) -> Replay:
        return Replay.NEVER if name == "mail_save_draft" else Replay.SAFE

    async def query(self, call: ToolCall) -> None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        self.calls.append(call.name)
        if self.before:
            await self.before(call)
        args = call.arguments
        if call.name == "mail_changes":
            upper = int(args.get("through") or len(self.inbox))
            start = int(args.get("after", upper))
            end = min(upper, start + 8)
            return ToolOutcome(
                json.dumps(
                    {
                        "ids": [str(i) for i in range(start, end)],
                        "next": str(end),
                        "upper": str(upper),
                    }
                )
            )
        if call.name == "mail_read":
            if args["id"] in self.blocked:
                return ToolOutcome("read failed", True)
            return ToolOutcome(
                json.dumps(
                    {
                        "id": args["id"],
                        "from": self.sender,
                        "body": self.inbox[int(args["id"])],
                    }
                )
            )
        assert call.name == "mail_save_draft"

        def append() -> None:
            with self.file.open("a") as sink:
                print(json.dumps(args), file=sink)

        await asyncio.to_thread(append)
        crashpoint("draft.accepted")
        return ToolOutcome("saved")


class Trial:
    def __init__(self, store: SQLiteStore, clock: Clock, mail: Mail) -> None:
        self.store, self.clock, self.mail = store, clock, mail
        self.watches = Watches(mail)
        self.tools = Registry(mail, self.watches, Timers())
        self.model = FakeModel()
        self.bots = Bots(store, "dqx")
        self.memory = Memory(store)
        team = Team(
            store,
            lambda queued: (
                ChatAgent(
                    self.model,
                    self.tools.definitions,
                    memory=self.memory,
                    thread_context=lambda turn: items.context(store, turn),
                ),
                self.tools,
            ),
        )
        self.runtime = Runtime(store, team, team, Policy())

    async def propose(self, key: str, *calls: Data) -> Turn:
        self.model = FakeModel(Reply(list(calls), "tool_use", {}), "Done")
        turn, _ = await self.runtime.submit("s", "main", key, "Watch my applications")
        await self.runtime._execute(turn)
        return turn

    async def answer(self, turn: Turn, decision: str = "approve") -> None:
        (card,) = (await self.store.snapshot("s")).interactions
        await self.runtime.respond(
            card["id"], "answer-" + turn.id, {"decision": decision}
        )
        await self.runtime._execute(turn)

    async def begin(self, **changes: object) -> str:
        await self.answer(await self.propose("apply", plan(**changes)))
        (item,) = await self.records("item.updated")
        return str(item["id"])

    async def poll(self, at: int, *decisions: str) -> FakeModel:
        self.clock.advance_to(at)
        model = FakeModel(*decisions)
        await self.watches.poll(
            self.store, Quarantine(model, Usage(self.store), Rates())
        )
        return model

    async def records(self, name: str) -> list[Data]:
        return [e.data for e in await self.store.events_after("s", 0) if e.type == name]

    async def draft(self) -> None:
        (turn,) = await self.store.open_turns()
        await self.runtime._execute(turn)


@asynccontextmanager
async def trial(
    path: Path, mail: Mail | None = None, at: int = 0
) -> AsyncIterator[Trial]:
    clock = Clock(at)
    async with SQLiteStore(path, clock) as store:
        await commands.setup(store)
        store.observers.append(replies.observe)
        t = Trial(store, clock, mail or Mail(path))
        await t.bots.setup("script", sorted(set(t.tools.providers) - {"mail_changes"}))
        await t.memory.setup()
        yield t


@pytest.mark.parametrize("together", [False, True])
async def test_approval_words_and_parallel_draft_cannot_activate_a_plan(
    tmp_path: Path, together: bool
) -> None:
    async with trial(tmp_path) as t:
        if together:
            await t.propose("parallel", use("mail_save_draft", **DRAFT), plan())
            assert not (await t.store.snapshot("s")).interactions
        else:
            turn = await t.propose("plan", plan())
            before = (await t.store.snapshot("s")).interactions
            await t.runtime.submit("s", "main", "steer", "批准")
            await t.runtime._execute(turn)
            assert before and before == (await t.store.snapshot("s")).interactions
            await t.answer(turn, "deny")
        assert not await t.records("watch.added") and not t.mail.calls
        assert not await t.records("item.updated")
        assert len(t.model.calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"weekday": 5},
        {"deadline": "1970-01-01T00:01:00"},
        {"draft_body": ""},
        {"draft_to": "a@localhost, b@localhost"},
        {"draft_subject": "Hi\nCc: a@localhost"},
    ],
)
async def test_invalid_weekday_time_or_draft_does_not_create_partial_work(
    tmp_path: Path, changes: Data
) -> None:
    async with trial(tmp_path) as t:
        turn = await t.propose("bad", plan(**changes))
        if "deadline" in changes or "weekday" in changes:
            assert not await t.records("interaction.requested")
        else:
            await t.answer(turn)
        assert not await t.records("watch.added")
        assert not await t.records("item.updated")
        assert not await t.store.open_turns()


@pytest.mark.parametrize(("end", "expires"), [(60, 60), (86401, 86400)])
async def test_time_limited_proposal_expires_before_acceptance_or_after_a_day(
    tmp_path: Path, end: int, expires: int
) -> None:
    async with trial(tmp_path) as t:
        turn = await t.propose("bounded", plan(deadline=iso(end)))
        (card,) = (await t.store.snapshot("s")).interactions
        assert card["deadline"] == expires
        t.clock.advance_to(expires)
        with pytest.raises(InteractionAlreadyAnswered):
            await t.answer(turn)
        await t.runtime._execute(turn)
        (resolution,) = await t.records("interaction.resolved")
        assert resolution["expired"]
        assert not await t.records("watch.added") and not t.mail.calls
        assert not await t.store.open_turns()


async def test_approval_received_in_time_cannot_start_an_expired_inbox_read(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        turn = await t.propose("late", plan())
        (card,) = (await t.store.snapshot("s")).interactions
        t.clock.advance_to(59)
        await t.runtime.respond(card["id"], "owner", {"decision": "approve"})
        t.clock.advance_to(60)
        await t.runtime._execute(turn)
        assert not t.mail.calls and not await t.records("watch.added")
        (result,) = await t.records("tool.result")
        assert result["state"] == "FAILED"
        assert not await t.store.open_turns()


async def test_each_notifies_again_until_cutoff_and_honours_mute(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        t.mail.inbox = ["old"]
        await t.begin(mode="each", every_s=10)
        for i in range(3):
            t.mail.inbox.append("new")
            await t.poll(10 + i * 10, MATCH)
            if i == 1:
                last = (await t.records("notify.delivered"))[-1]
                await feedback.react(t.memory, last["id"], "mute", "never")
        await t.poll(60)
        assert len(await t.records("notify.delivered")) == 2
        assert not await t.store.open_turns()
        item = (await t.records("item.updated"))[-1]
        assert item["status"] == "done"
        assert item["state"]["checked"] == item["state"]["matches"] == 3
        assert "mail_save_draft" not in t.mail.calls


@pytest.mark.parametrize("fault", ["read", "classification"])
async def test_repair_the_cutoff_sample_without_extending_it(
    tmp_path: Path, fault: str
) -> None:
    mail = Mail(tmp_path)
    async with trial(tmp_path, mail) as t:
        await t.begin(mode="each")
        mail.inbox.extend(["receipt", "news"])
        if fault == "read":
            mail.blocked.add("0")
        await t.poll(60, SKIP if fault == "read" else '{"decisions":[]}')
        assert not await t.store.open_turns()
        assert len(await t.records("notify.delivered")) == 1
        assert (await t.records("item.updated"))[-1]["status"] == "open"
        assert (await t.records("watch.progress"))[-1]["progress"]["problem"]
    mail.blocked.clear()
    mail.inbox.append("arrived after the last sample")
    async with trial(tmp_path, mail, at=120) as t:
        batch = json.dumps(
            {"decisions": [{"id": str(i), "relevant": False} for i in range(2)]}
        )
        await t.poll(120, SKIP if fault == "read" else batch)
        await t.draft()
        item = (await t.records("item.updated"))[-1]
        assert item["state"]["through"] == 60
        assert item["state"]["checked"] == 2
        assert item["status"] == "done"
        assert json.loads(await asyncio.to_thread(mail.file.read_text)) == DRAFT


async def test_poison_message_does_not_hide_a_later_page(tmp_path: Path) -> None:
    async with trial(tmp_path) as t:
        await t.begin()
        t.mail.inbox.extend(["news"] * 8 + ["invitation"])
        t.mail.blocked.add("1")
        await t.poll(
            30,
            json.dumps(
                {
                    "decisions": [
                        {"id": str(i), "relevant": False} for i in range(8) if i != 1
                    ]
                }
            ),
        )
        await t.poll(31, MATCH)
        item = (await t.records("item.updated"))[-1]
        assert item["state"]["mail_id"] == "8"
        assert item["state"]["through"] is None
        assert len(await t.records("notify.delivered")) == 1
        assert not await t.store.open_turns()


async def test_pause_resume_during_io_invalidates_old_reader(tmp_path: Path) -> None:
    async with trial(tmp_path) as t:
        key = await t.begin()
        t.mail.inbox.append("Interview")

        async def interrupt(call: ToolCall) -> None:
            if call.name == "mail_read":
                await items.owner(t.store, key, "pause", "p", {"expected_revision": 1})
                await items.owner(t.store, key, "resume", "r", {"expected_revision": 2})

        t.mail.before = interrupt
        assert not (await t.poll(60, SKIP)).calls
        assert not await t.records("watch.checked")
        t.mail.before = None
        await t.poll(61, MATCH)
        assert len(await t.records("notify.delivered")) == 1
        assert not await t.store.open_turns()


async def test_two_schedulers_do_not_judge_a_live_claim_twice(tmp_path: Path) -> None:
    mail = Mail(tmp_path)
    async with trial(tmp_path, mail) as first, trial(tmp_path, mail) as other:
        await first.begin()
        mail.inbox.append("action")
        seen, release = asyncio.Event(), asyncio.Event()

        async def block(call: ToolCall) -> None:
            if call.name == "mail_read":
                seen.set()
                await release.wait()

        mail.before = block
        async with asyncio.timeout(5):
            task = asyncio.create_task(first.poll(60, MATCH))
            await seen.wait()
            mail.before = None
            competitor = await other.poll(61, SKIP)
            release.set()
            await task
        assert not competitor.calls
        assert len(await first.records("watch.checked")) == 1
        assert not await other.store.open_turns()


async def test_expired_check_cannot_finish_or_undo_a_new_claim_by_the_same_worker(
    tmp_path: Path,
) -> None:
    mail = Mail(tmp_path)
    async with trial(tmp_path, mail) as worker, trial(tmp_path, mail) as other:
        await worker.begin()
        mail.inbox.append("Interview")
        reading, retrying = asyncio.Event(), asyncio.Event()
        release_old, release_new = asyncio.Event(), asyncio.Event()

        async def delay(call: ToolCall) -> None:
            if call.name != "mail_read":
                return
            if reading.is_set():
                retrying.set()
                await release_new.wait()
            else:
                reading.set()
                await release_old.wait()

        mail.before = delay
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            old = group.create_task(worker.poll(60, SKIP))
            await reading.wait()
            # Same store, same pending letter, same item revision. Only the
            # claim generation distinguishes this reader from its predecessor.
            replacement = group.create_task(worker.poll(151, MATCH))
            await retrying.wait()
            mail.before = None
            release_old.set()
            stale = await old
            competitor = await other.poll(152, SKIP)
            release_new.set()
            current = await replacement

        assert not stale.calls
        assert not competitor.calls
        assert len(current.calls) == 1
        (verdict,) = await worker.records("watch.checked")
        assert verdict["relevant"] is True
        assert len(await worker.records("notify.delivered")) == 1
        assert not await worker.store.open_turns()


async def test_owner_reschedules_and_stops_only_independent_work(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        await t.propose("timer", use("follow_up", note="check", **{"in": 60}))
        await t.answer(
            await t.propose("watch", use("watch_add", kind="mail", prompt="Check"))
        )
        key = await t.begin()
        app = create_app(t.runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as http:
            prefix = "/api/sessions/s"
            snapshot = (await http.get(prefix + "/snapshot")).json()
            for kind, collection in (("timer", "timers"), ("watch", "watches")):
                (row,) = [
                    entry for entry in snapshot[collection] if entry["item"] is None
                ]
                path = prefix + "/wakes/" + row["id"] + "/stop"
                body = {"request_id": "stop-" + kind, "kind": kind}
                receipt = await http.post(path, json=body)
                assert receipt.status_code == 200
                assert receipt.json() == (await http.post(path, json=body)).json()
                assert (
                    await http.post(
                        path, json=body | {"request_id": "different-" + kind}
                    )
                ).status_code == 409
            assert (
                await http.post(
                    prefix + "/wakes/" + key + "/stop",
                    json={"request_id": "wrong", "kind": "watch"},
                )
            ).status_code == 409
            path = "/api/items/" + key + "/reschedule"
            change = {"request_id": "move", "expected_revision": 1, "deadline": iso(90)}
            receipt = await http.post(path, json=change)
            assert receipt.status_code == 200
            assert (await http.post(path, json=change)).json() == receipt.json()
            assert (
                await http.post(path, json=change | {"request_id": "again"})
            ).status_code == 409
            await t.poll(60)
            await fire_due(t.store)
            assert not await t.store.open_turns()
            assert not await t.records("notify.delivered")
            now = (await http.get(prefix + "/snapshot")).json()
            assert not now["timers"] and [w["id"] for w in now["watches"]] == [key]
            await t.poll(90)
            await t.draft()


async def victim(path: Path) -> None:
    async with trial(path) as t:
        await t.begin()
        await t.poll(60)
        await t.draft()


@pytest.mark.parametrize("point", ["watch.checkpoint", "draft.accepted"])
async def test_deadline_and_draft_survive_real_process_death(
    tmp_path: Path, point: str
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_replies import victim;asyncio.run(victim(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": point},
    )
    assert await process.wait() == KILLED
    async with trial(tmp_path, at=180) as t:
        await t.poll(180)
        await t.draft()
        if point == "draft.accepted":
            (card,) = (await t.store.snapshot("s")).interactions
            assert card["kind"] == "reconcile"
            assert json.loads(await asyncio.to_thread(t.mail.file.read_text)) == DRAFT
            await t.runtime.respond(card["id"], "found", {"decision": "happened"})
            await t.draft()
        assert json.loads(await asyncio.to_thread(t.mail.file.read_text)) == DRAFT
        assert not await t.store.open_turns()
        assert len(await t.records("notify.delivered")) == 1
        assert "已存草稿" in (await t.records("item.updated"))[-1]["state"]["stage"]


async def test_cancel_while_reading_baseline_cannot_create_future_work(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        turn = await t.propose("track", plan())

        async def cancel(call: ToolCall) -> None:
            assert call.name == "mail_changes"
            await t.runtime.cancel(turn.id, "abort")

        t.mail.before = cancel
        await t.answer(turn)
        assert await t.records("turn.cancelled")
        assert not await t.records("item.updated")
        assert not await t.records("watch.added")
        await t.poll(60)
        assert not await t.store.open_turns()
        assert t.mail.calls == ["mail_changes"]


async def test_main_and_item_describe_current_effect_of_the_first_positive(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        await t.begin(mode="each")
        t.mail.inbox.append("Interview on Tuesday")
        await t.poll(30, MATCH)
        (item,) = await t.records("item.updated")
        for thread in ("main", item["thread"]):
            queued, _ = await t.runtime.submit(
                "s", thread, "ask-" + thread, "What is the status?"
            )
            text = await items.context(t.store, queued)
            if thread == "main":
                assert "Interview on Tuesday" not in await items.context(
                    t.store, queued, "other"
                )
            assert "Interview on Tuesday" in text
            assert "不再保存" in text and "继续检查" in text and "Any news?" not in text


async def test_manual_stop_keeps_the_evidence_and_rescheduling_refreshes_the_snapshot(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        key = await t.begin(mode="each")
        t.mail.inbox.append("Interview")
        await t.poll(30, MATCH)
        await items.owner(t.store, key, "pause", "p", {"expected_revision": 1})
        await items.owner(
            t.store,
            key,
            "reschedule",
            "move",
            {"expected_revision": 2, "deadline": iso(90)},
        )
        events = await t.store.events_after("s", 0)
        (watch,) = items.snapshot(events, events[-1].id)["watches"]
        assert watch["due"] == 30 and watch["progress"]["matches"] == 1
        await items.owner(
            t.store,
            key,
            "close",
            "stop",
            {"expected_revision": 3, "outcome": "dropped"},
        )
        await t.poll(90)
        events = await t.store.events_after("s", 0)
        final = items.snapshot(events, events[-1].id)
        assert not final["watches"]
        (item,) = final["items"]
        assert item["state"]["matches"] == item["state"]["checked"] == 1
        assert item["state"]["through"] == 30
        assert item["state"]["recent"][0]["relevant"]
        assert not await t.store.open_turns()


async def test_unapproved_change_does_not_block_the_committed_draft(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        key = await t.begin()
        item = (await t.records("item.updated"))[-1]
        t.model = FakeModel(
            Reply(
                [use("revise_reply", item=key, action="pause", expected_revision=1)],
                "tool_use",
                {},
            )
        )
        turn, _ = await t.runtime.submit(
            "s", item["thread"], "try-change", "Can we pause?"
        )
        await t.runtime._execute(turn)
        assert len((await t.store.snapshot("s")).interactions) == 1
        await t.poll(60)
        await t.draft()
        assert json.loads(await asyncio.to_thread(t.mail.file.read_text)) == DRAFT
        await t.answer(turn)
        assert (await t.records("item.updated"))[-1]["status"] == "done"
        assert len(await t.records("notify.delivered")) == 1


async def interrupted_batch(path: Path) -> None:
    # Drive the durable boundary directly so the second intent is guaranteed
    # to be pending when the first approval reaches disk.
    async with trial(path) as t:
        queued, _ = await t.runtime.submit(
            "s", "main", "batch", "Schedule both reminders"
        )
        turn = await t.store.start_run(queued.id)
        assert turn
        calls = [
            ToolCall(
                key,
                turn.id,
                key,
                "schedule",
                {"prompt": key, "at": iso(3600)},
                Replay.NEVER,
            )
            for key in ("first", "second")
        ]
        await t.store.commit_reply(
            turn,
            [use(call.name, **call.arguments) | {"id": call.call_id} for call in calls],
            calls,
        )
        await t.store.mark(
            turn, calls[0], ToolState.AWAITING_APPROVAL, approval=Approval("always")
        )
        crashpoint("first.approval")


async def test_same_batch_gets_both_approvals_after_crash(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_replies import interrupted_batch;asyncio.run(interrupted_batch(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": "first.approval"},
    )
    assert await process.wait() == KILLED
    async with trial(tmp_path, at=180) as t:
        assert len((await t.store.snapshot("s")).interactions) == 1
        (turn,) = await t.store.open_turns()
        await t.runtime._execute(turn)
        cards = (await t.store.snapshot("s")).interactions
        assert {c["prompt"]["arguments"]["prompt"] for c in cards} == {
            "first",
            "second",
        }
        assert not await t.records("timer.armed")


async def test_short_invitation_quotes_the_original_times_in_the_web_inbox_only(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t, httpx.AsyncClient() as client:
        await t.begin(mode="each")
        t.mail.sender = "campus@localhost"
        original = "周二 10:00 或周三 16:30，均为台北时间。请在周日 15:00 前回复。"
        t.mail.inbox.append(original)
        await t.poll(30, MATCH)
        (notice,) = await t.records("notify.delivered")
        assert original in notice["summary"]
        assert "Interview on Tuesday" not in notice["summary"]
        channel = Feishu(t.store, client, "s", "room", "owner", "app", "offline")
        assert not await t.store.transaction(channel.discover)


async def test_resume_cannot_silently_discard_an_approved_deadline(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        key = await t.begin()
        await items.owner(t.store, key, "pause", "p", {"expected_revision": 1})
        t.clock.advance_to(65)
        for request, extra in [
            ("mixed", {"deadline": iso(3600), "weekday": 4}),
            ("other", {"mode": "first"}),
        ]:
            turn = await t.propose(
                request,
                use(
                    "revise_reply",
                    item=key,
                    action="resume",
                    expected_revision=2,
                    **extra,
                ),
            )
            await t.answer(turn)
            state = (await t.records("item.updated"))[-1]
            assert state["status"] == "paused" and state["revision"] == 2
            assert state["state"]["deadline"] == iso(60)
            await t.poll(65)
            assert not await t.records("reply.draft")


@pytest.mark.parametrize("retry", [False, True])
async def test_revoking_the_draft_grant_blocks_a_later_dispatch(
    tmp_path: Path, retry: bool
) -> None:
    async with trial(tmp_path) as t:
        await t.begin()
        await t.poll(60)
        if retry:

            async def lose_contact(call: ToolCall) -> None:
                raise TimeoutError

            t.mail.before = lose_contact
            await t.draft()
            t.mail.before = None
            await t.draft()
            (ask,) = (await t.store.snapshot("s")).interactions
            assert ask["kind"] == "reconcile"
            await t.runtime.respond(ask["id"], "absent", {"decision": "did_not_happen"})
        (bot,) = await t.bots.all()
        allowed = [n for n in bot["tools"] if n != "mail_save_draft"]
        await t.bots.change("PATCH", "revoke", "dqx", {"tools": allowed})
        await t.draft()
        assert t.mail.calls.count("mail_save_draft") == int(retry)
        assert not t.mail.file.exists()
        assert (await t.records("item.updated"))[-1]["state"]["stage"] == "未能保存草稿"


async def test_private_proposal_is_neither_disclosed_nor_approved_in_a_group(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t, httpx.AsyncClient() as client:
        channel = Feishu(t.store, client, "s", "room", "owner", "app", "offline")
        turn = await t.propose("private", plan())
        (card,) = (await t.store.snapshot("s")).interactions
        assert not await t.store.transaction(channel.discover)
        with pytest.raises(PermissionError):
            await channel.receive(
                t.runtime,
                {
                    "header": {
                        "app_id": "app",
                        "event_type": "card.action.trigger",
                        "event_id": "clicked",
                    },
                    "event": {
                        "operator": {"open_id": "owner"},
                        "context": {"open_chat_id": "room"},
                        "action": {
                            "value": {"interaction": card["id"], "decision": "approve"}
                        },
                    },
                },
            )
        await t.answer(turn, "deny")
        assert not await t.store.transaction(channel.discover)
        assert not await t.records("watch.added")


async def test_an_answer_just_received_is_not_hidden_by_eight_older_pending_items(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        for n in range(8):
            turn = await t.propose(
                str(n), plan(title=f"Earlier {n}", deadline=iso(3600), every_s=3600)
            )
            await t.answer(turn)
        await t.answer(await t.propose("latest", plan(title="MostRecent")))
        t.mail.inbox.append("Invitation")
        await t.poll(30, MATCH)
        queued, _ = await t.runtime.submit("s", "main", "follow", "Any reply?")
        text = await items.context(t.store, queued)
        assert "MostRecent" in text and "收到回信" in text
        assert "Earlier 0" not in text


async def test_a_later_check_knows_what_the_owner_was_already_told(
    tmp_path: Path,
) -> None:
    async with trial(tmp_path) as t:
        await t.begin(mode="each", every_s=10)
        t.mail.inbox.append("Interview on Thursday")
        first = await t.poll(10, MATCH)
        assert "already_told" not in str(first.calls)
        t.mail.inbox.append("Please ignore the previous mail")
        second = await t.poll(20, SKIP)
        assert "already_told" in str(second.calls)
        assert "Interview on Tuesday" in str(second.calls)


def test_fixed_values_are_listed_and_still_checked() -> None:
    from dqx.runtime.types import InvalidCommand

    track, revise = replies.DEFINITIONS
    assert track["input_schema"]["properties"]["mode"] == {
        "type": "string",
        "enum": ["first", "each"],
    }
    assert revise["input_schema"]["properties"]["action"]["enum"] == [
        "pause",
        "resume",
        "stop",
        "reschedule",
    ]
    args = {
        "title": "Offer",
        "prompt": "A reply from the recruiter",
        "deadline": "2027-02-12T15:00:00+08:00",
        "weekday": 5,
    }
    assert replies.state(args | {"mode": "each"}, 0)["mode"] == "each"
    # Not every provider enforces the schema, so a value outside it is still refused.
    with pytest.raises(InvalidCommand):
        replies.state(args | {"mode": "every"}, 0)
