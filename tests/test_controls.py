import asyncio
from contextlib import aclosing
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Event,
    InteractionAlreadyAnswered,
    Run,
    ToolCall,
    ToolOutcome,
)
from tests.fake import FakeModel
from tests.test_interactions import Mail, wait_for_approval
from tests.test_runtime import Clock


async def cancelled(runtime: Runtime, turn_id: str) -> list[Event]:
    async with aclosing(runtime.subscribe("s", 0)) as stream:
        async for event in stream:
            if (
                isinstance(event, Event)
                and event.turn == turn_id
                and event.type == "turn.cancelled"
            ):
                break
    return [e for e in await runtime.store.events_after("s", 0) if e.turn == turn_id]


async def test_cancel_queued_and_running(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class Thinking:
        async def run(self, run: Run) -> None:
            entered.set()
            await release.wait()
            await run.reply([{"type": "text", "text": "too late"}])

    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, Thinking()) as runtime,
    ):
        first, _ = await runtime.submit("s", "t", "1", "first")
        await entered.wait()
        queued, _ = await runtime.submit("s", "t", "2", "second")
        await runtime.cancel(queued.id, "drop")
        dropped = await cancelled(runtime, queued.id)
        assert not any(e.type == "turn.started" for e in dropped)
        receipt = await runtime.cancel(first.id, "stop")
        release.set()
        await cancelled(runtime, first.id)
        assert await runtime.cancel(first.id, "stop") == receipt
        events = await store.events_after("s", 0)

    assert [e.turn for e in events if e.type == "turn.cancelled"] == [
        queued.id,
        first.id,
    ]
    assert not any(e.data.get("role") == "assistant" for e in events)


@pytest.mark.parametrize("started", [False, True], ids=["waiting", "executing"])
async def test_cancel_mail(tmp_path: Path, started: bool) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowMail(Mail):
        async def start(self, call: ToolCall) -> ToolOutcome:
            entered.set()
            await release.wait()
            return await super().start(call)

    mail = SlowMail()
    use = {"type": "tool_use", "id": "m", "name": "send_email", "input": {}}
    model = FakeModel(Reply([use], "tool_use", {}), "too late")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "request", "send it")
        card = await wait_for_approval(runtime)
        if started:
            await runtime.respond(card, "allow", {"decision": "approve"})
            await entered.wait()
        await runtime.cancel(turn.id, "stop")
        release.set()
        events = await cancelled(runtime, turn.id)
        if not started:
            with pytest.raises(InteractionAlreadyAnswered):
                await runtime.respond(card, "late", {"decision": "approve"})

    assert [e.data["id"] for e in events if e.type == "interaction.resolved"] == [card]
    assert mail.sent == (["m"] if started else [])
    if started:
        (result,) = [e for e in events if e.type == "tool.result"]
        assert result.data["result"]["content"] == "sent"
    else:
        assert not any(e.type == "tool.started" for e in events)
    assert len(model.calls) == 1
    assert [e.data["role"] for e in events if e.type == "message.committed"] == [
        "user",
        "assistant",
    ]
