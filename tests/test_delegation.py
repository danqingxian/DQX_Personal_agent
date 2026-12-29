from pathlib import Path

import pytest

from dqx.app import delegation
from dqx.app.bots import Bots
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import InvalidCommand
from dqx.runtime.types import Run as RunPort
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_bots import profile
from tests.test_items import claim


async def begin(store: SQLiteStore, wait: bool = True) -> tuple[Runtime, Run, str]:
    bots = Bots(store, "iris")
    await bots.setup("script", ["delegate"])
    await bots.change("POST", "create", "rose", profile("rose", ["mail_send"]))
    await delegation.setup(store)
    runtime = Runtime(store, ChatAgent(FakeModel()), delegation.Delegate(), Policy())
    queued, _ = await runtime.submit("s", "main", "owner", "private conversation")
    parent = await claim(runtime, queued.id)
    await parent.reply(
        [
            {
                "type": "tool_use",
                "id": "d",
                "name": "delegate",
                "input": {"to": "rose", "task": "draft", "wait": wait},
            }
        ]
    )
    await parent.settle()
    child = next(
        e.data["child"] for e in parent.history() if e.type == "delegation.started"
    )
    return runtime, parent, child


async def test_message_origins_across_delegation_and_steer(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime, parent, key = await begin(store, wait=False)
        await parent.reply([{"type": "text", "text": "drafting"}])
        child = await claim(runtime, key)
        await runtime.steer(key, "edit", "shorter")
        assert await child.inbox()
        await child.reply([{"type": "text", "text": "short draft"}])
        assert await delegation.drain(store) == 1

        events = await store.events_after("s", 0)
        messages = [e for e in events if e.type == "message.committed"]
        snapshot = await store.snapshot("s")
        assert [(m["id"], m["origin"]) for m in snapshot.messages] == [
            (e.id, e.data["origin"]) for e in messages
        ]
        assert [
            (e.data["role"], e.data["origin"]) for e in messages if e.thread == "main"
        ] == [
            ("user", "owner"),
            ("assistant", None),
            ("user", None),
            ("assistant", None),
            ("user", "delegate"),
        ]
        assert [
            (e.data["role"], e.data["origin"]) for e in messages if e.turn == key
        ] == [("user", "delegate"), ("user", "owner"), ("assistant", None)]


async def test_a_question_during_delegation_does_not_wait_for_anything_else(
    tmp_path: Path,
) -> None:
    """The Turn already waits for the child. It cannot also wait for the desktop."""

    async def desktop_is_taken(run: RunPort) -> str:
        await run.wait("desktop", 100)
        return ""

    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime, parent, _ = await begin(store)
        await runtime.submit("s", "main", "ask", "how far is it?")
        again = await claim(runtime, parent.turn.id)
        model = FakeModel("Rose is still drafting.")
        await ChatAgent(model, [], checkpoint=desktop_is_taken).run(again)
        assert again.finished and len(model.calls) == 1
        assert (await store.events_after("s", 0))[-1].type == "turn.waiting"


async def test_child_approval_chain_and_idempotent_delivery(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime, parent, key = await begin(store)
        assert parent.finished
        (card,) = (await store.snapshot("s")).interactions
        assert "policy" not in card["prompt"]
        with pytest.raises(InvalidCommand):
            await runtime.respond(card["id"], "fake", {"decision": "result"})
        child = await claim(runtime, key)
        assert "private conversation" not in str(child.history())
        await child.reply(
            [{"type": "tool_use", "id": "m", "name": "mail_send", "input": {}}]
        )
        await child.settle()
        cards = (await store.snapshot("s")).interactions
        approval = next(c for c in cards if c["kind"] == "approval")
        assert approval["prompt"]["chain"] == ["iris", "rose"]
        assert approval["prompt"]["policy"] == "always"
        await runtime.respond(approval["id"], "deny", {"decision": "deny"})
        child = await claim(runtime, key)
        await child.settle()
        await child.reply([{"type": "text", "text": "complete"}])
        assert await delegation.drain(store) == 1
        assert await delegation.drain(store) == 0
        again = await claim(runtime, parent.turn.id)
        await again.settle()
        await again.settle()
        assert [e.type for e in again.history()].count("tool.result") == 1
        assert "complete" in str(again.history())
        await again.reply([{"type": "text", "text": "done"}])
        assert not (await store.snapshot("s")).turns


@pytest.mark.parametrize("busy", [True, False])
async def test_background_reply_queues_behind_current_work(
    tmp_path: Path, busy: bool
) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime, parent, key = await begin(store, False)
        assert not parent.finished
        await parent.reply([{"type": "text", "text": "still working"}])
        work = None
        if busy:
            busy_turn, _ = await runtime.submit("s", "main", "next", "something else")
            work = await claim(runtime, busy_turn.id)
        child = await claim(runtime, key)
        await child.reply([{"type": "text", "text": "later"}])
        assert await delegation.drain(store) == 1
        last = (await store.snapshot("s")).turns[-1]
        if busy:
            assert not await store.start_run(last.id)
            assert work
            await work.reply([{"type": "text", "text": "done"}])
        reply = await claim(runtime, last.id)
        assert "later" in str(reply.history())
        assert any(
            e.type == "turn.tainted" and e.turn == last.id for e in reply.history()
        )


async def test_steer_then_cancel_reaches_waiting_worker(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime, parent, key = await begin(store)
        child = await claim(runtime, key)
        await child.reply(
            [{"type": "tool_use", "id": "m", "name": "mail_send", "input": {}}]
        )
        await child.settle()
        await runtime.steer(parent.turn.id, "adjust", "stop composing")
        assert any(
            e.turn == key
            and e.type == "signal.received"
            and e.data["payload"]["text"] == "stop composing"
            for e in await store.events_after("s", 0)
        )
        await runtime.cancel(parent.turn.id, "stop")
        assert not (await store.snapshot("s")).turns
        assert await delegation.drain(store) == 1
        assert not any(
            e.type == "delegation.delivered" for e in await store.events_after("s", 0)
        )
