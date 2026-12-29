import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Message, RequestIdConflict
from tests.fake import FakeModel
from tests.test_interactions import Mail, wait_for_approval
from tests.test_runtime import Clock, until_done


class Held(FakeModel):
    def __init__(self, pause_at: int, *replies: str | Reply) -> None:
        super().__init__(*replies)
        self.pause_at = pause_at
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if len(self.calls) + 1 == self.pause_at:
            self.entered.set()
            await self.release.wait()
        async for part in super().stream(system, messages, tools):
            yield part


async def wait_again(runtime: Runtime, cursor: int, interaction: str) -> None:
    async with aclosing(runtime.subscribe("s", cursor)) as stream:
        async for event in stream:
            if isinstance(event, Event) and event.type == "turn.waiting":
                assert event.data["interaction"] == interaction
                return
    raise AssertionError("stream ended before the approval wait")


async def test_steer_during_model_call_is_consumed_on_next_pass(tmp_path: Path) -> None:
    model = Held(1, "long draft", "short draft")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model)) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "start", "draft it")
        await model.entered.wait()
        receipt = await runtime.steer(turn.id, "edit", "shorter")
        assert await runtime.steer(turn.id, "edit", "shorter") == receipt
        with pytest.raises(RequestIdConflict):
            await runtime.steer(turn.id, "edit", "longer")
        with pytest.raises(RequestIdConflict):
            await runtime.submit("s", "another-thread", "edit", "shorter")
        model.release.set()
        events = await until_done(runtime)
        assert await runtime.steer(turn.id, "edit", "shorter") == receipt

    assert events[-1].type == "turn.succeeded"
    assert {event.turn for event in events} == {turn.id}
    assert len([event for event in events if event.type == "signal.consumed"]) == 1
    first, second = model.calls
    assert first[-1]["content"][0]["text"] == "draft it"
    assert second[-1] == {
        "role": "user",
        "content": [{"type": "text", "text": "shorter"}],
    }
    assert events[-2].data["content"][0]["text"] == "short draft"


async def test_submit_while_waiting_preserves_the_original_approval(
    tmp_path: Path,
) -> None:
    use = {"type": "tool_use", "name": "send_email", "id": "m", "input": {}}
    mail = Mail()
    model = FakeModel(Reply([use], "tool_use", {}), "The draft is ready.", "Done.")
    question = ("s", "t", "follow-up", "Is the draft ready?")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "start", "send it")
        interaction = await wait_for_approval(runtime)
        cursor = (await runtime.snapshot("s")).cursor
        original, created = await runtime.submit(*question)
        assert original.id == turn.id and not created
        await wait_again(runtime, cursor, interaction)
        snapshot = await runtime.snapshot("s")
        assert snapshot.messages[-1]["content"][0]["text"] == "The draft is ready."
        assert not mail.sent
        with pytest.raises(RequestIdConflict):
            await runtime.respond(interaction, "follow-up", {"decision": "approve"})
        await runtime.respond(interaction, "answer", {"decision": "approve"})
        events = await until_done(runtime)
        # Retrying the converted submit after completion must not create a new Turn.
        retry, created = await runtime.submit(*question)
        assert retry.id == turn.id and not created
        with pytest.raises(RequestIdConflict):
            await runtime.submit("s", "t", "follow-up", "changed")

    assert events[-1].type == "turn.succeeded" and events[-1].turn == turn.id
    assert mail.sent == ["m"]
    assert [e.type for e in events if e.type.startswith("interaction.")] == [
        "interaction.requested",
        "interaction.resolved",
    ]
    results = [
        block
        for event in events
        if event.type == "message.committed"
        for block in event.data["content"]
        if block["type"] == "tool_result"
    ]
    assert [block["content"] for block in results] == ["sent"]
    pending = [
        block
        for message in model.calls[1]
        if message["role"] == "user"
        for block in message["content"]
    ]
    assert pending[-2]["tool_use_id"] == "m"
    assert pending[-1]["text"] == question[-1]
    assert "sent" in model.calls[-1][-1]["content"][-1]["text"]


async def test_submit_ids_are_scoped_to_the_session(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        first, _ = await store.accept_turn("s", "a", "same", "question")
        with pytest.raises(RequestIdConflict):
            await store.accept_turn("s", "b", "same", "question")
        other, created = await store.accept_turn("other", "a", "same", "question")
        assert created and other.id != first.id


async def test_consumed_steer_is_still_answered_after_restart(tmp_path: Path) -> None:
    clock, mail = Clock(), Mail()
    use = {"type": "tool_use", "name": "send_email", "id": "m", "input": {}}
    model = Held(2, Reply([use], "tool_use", {}))
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "start", "send it")
        interaction = await wait_for_approval(runtime)
        await runtime.steer(turn.id, "check", "ready?")
        await model.entered.wait()
        snapshot = await runtime.snapshot("s")
        assert snapshot.messages[-1]["content"][0]["text"] == "ready?"

    clock.time += 31
    resumed = FakeModel("Yes.", "Done.")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(resumed), mail, Policy()) as runtime,
    ):
        await wait_again(runtime, snapshot.cursor, interaction)
        messages = (await runtime.snapshot("s")).messages
        assert messages[-1]["content"][0]["text"] == "Yes."
        assert len(messages) == len(snapshot.messages) + 1
        assert resumed.calls[0][-1]["content"][-1]["text"] == "ready?"
        assert not mail.sent
        await runtime.respond(interaction, "approve", {"decision": "approve"})
        events = await until_done(runtime)

    assert events[-1].type == "turn.succeeded" and events[-1].turn == turn.id
    assert mail.sent == ["m"]


async def test_steering_is_not_an_application_of_the_tool_result() -> None:
    from evals.tool_crash import trial

    await trial("steer", "tool.applied")
