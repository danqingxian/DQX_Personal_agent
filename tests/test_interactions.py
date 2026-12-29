import asyncio
import os
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Event,
    InteractionAlreadyAnswered,
    Replay,
    RequestIdConflict,
    Run,
    ToolCall,
    ToolOutcome,
)
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


class Mail:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def replay(self, name: str) -> Replay:
        return Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        self.sent.append(call.call_id)
        return ToolOutcome("sent")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        raise AssertionError("mail cannot be queried")


async def wait_for_approval(runtime: Runtime) -> str:
    async with aclosing(runtime.subscribe("s", 0)) as stream:
        async for event in stream:
            if isinstance(event, Event) and event.type == "turn.waiting":
                break
    events = await runtime.store.events_after("s", 0)
    (interaction,) = [e for e in events if e.type == "interaction.requested"]
    assert interaction.data["kind"] == "approval"
    return interaction.data["id"]


@pytest.mark.parametrize("decision", ["approve", "deny", "expire", "unknown"])
async def test_mail_permission(tmp_path: Path, decision: str) -> None:
    clock, mail = Clock(), Mail()
    name = "unregistered" if decision == "unknown" else "send_email"
    use = {"type": "tool_use", "id": "m", "name": name, "input": {}}
    model = FakeModel(Reply([use], "tool_use", {}), "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "request", "send it")
        if decision != "unknown":
            interaction = await wait_for_approval(runtime)
            assert not mail.sent and len(model.calls) == 1
            if decision == "expire":
                clock.time += 86401
                runtime.wake()
                with pytest.raises(InteractionAlreadyAnswered):
                    await runtime.respond(interaction, "late", {"decision": "approve"})
            else:
                answer = {"decision": decision}
                receipt = await runtime.respond(interaction, "reply", answer)
                assert await runtime.respond(interaction, "reply", answer) == receipt
                other = {"decision": "deny" if decision == "approve" else "approve"}
                with pytest.raises(RequestIdConflict):
                    await runtime.respond(interaction, "reply", other)
                with pytest.raises(InteractionAlreadyAnswered):
                    await runtime.respond(interaction, "second", other)
        events = await until_done(runtime)
        snapshot = await runtime.snapshot("s")

    assert events[-1].type == "turn.succeeded" and events[-1].turn == turn.id
    assert mail.sent == (["m"] if decision == "approve" else [])
    # The finished Turn's runs are gone; the owner's no or silence still reads as such.
    assert snapshot.tool_runs == []
    how = {"deny": "deny", "expire": "expired"}.get(decision)
    assert snapshot.refused == (
        [{"turn": turn.id, "call_id": "m", "how": how}] if how else []
    )
    interactions = [e.type for e in events if e.type.startswith("interaction.")]
    assert interactions == (
        []
        if decision == "unknown"
        else ["interaction.requested", "interaction.resolved"]
    )
    (result,) = model.calls[1][-1]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "m"
    assert result["is_error"] == (decision != "approve")
    if decision == "approve":
        assert result["content"] == "sent"
    if decision == "deny":
        assert "denied" in result["content"].lower()
    if decision == "expire":
        assert "expired" in result["content"].lower()


@pytest.mark.parametrize("first", ["approve", "deny", "race"])
async def test_single_answer_survives_restart(tmp_path: Path, first: str) -> None:
    clock, mail = Clock(), Mail()
    use = {"type": "tool_use", "id": "m", "name": "send_email", "input": {}}
    model = FakeModel(Reply([use], "tool_use", {}), "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        await runtime.submit("s", "t", "request", "send it")
        card = await wait_for_approval(runtime)

    if first == "race":
        async with SQLiteStore(tmp_path, clock) as a, SQLiteStore(tmp_path, clock) as b:
            pc, phone = await asyncio.gather(
                a.respond(card, "pc", {"decision": "approve"}),
                b.respond(card, "phone", {"decision": "deny"}),
                return_exceptions=True,
            )
        approved = isinstance(pc, dict)
        winner, loser = (pc, phone) if approved else (phone, pc)
        assert isinstance(winner, dict)
        assert isinstance(loser, InteractionAlreadyAnswered)
    else:
        # Kill the answering process before it can wake any worker or reply to the client.
        child = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-m",
                "tests.test_interactions",
                str(tmp_path),
                card,
                first,
            ],
            cwd=Path(__file__).parents[1],
            env={**os.environ, "DQX_CRASH_AT": "answer.committed"},
            timeout=10,
            check=False,
        )
        assert child.returncode == KILLED
        approved = first == "approve"
        async with SQLiteStore(tmp_path, clock) as retry:
            # A retry could otherwise hide the loss of the original answer.
            history = await retry.events_after("s", 0)
            answers = [e for e in history if e.type == "interaction.resolved"]
            assert [e.data["answer"] for e in answers] == [{"decision": first}]
            assert [t.id for t in await retry.open_turns()] == [answers[0].turn]
            opposite = {"decision": "deny" if approved else "approve"}
            with pytest.raises(InteractionAlreadyAnswered):
                await retry.respond(card, "pc", opposite)
            receipt = await retry.respond(card, "phone", {"decision": first})
            assert receipt["request_id"] == "phone"
            with pytest.raises(RequestIdConflict):
                await retry.respond(card, "phone", opposite)

    assert not mail.sent
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as reopened,
        Runtime(reopened, ChatAgent(model), mail, Policy()) as resumed,
    ):
        events = await until_done(resumed)
    assert events[-1].type == "turn.succeeded"
    assert sum(e.type == "interaction.resolved" for e in events) == 1
    assert mail.sent == (["m"] if approved else [])


async def test_failed_turn_closes_open_approval(tmp_path: Path) -> None:
    class Agent(ChatAgent):
        async def run(self, run: Run) -> None:
            if run.number == 1:
                await super().run(run)
            else:
                await run.inbox()
                await run.fail("unavailable", "Cannot answer the follow-up")

    use = {"type": "tool_use", "id": "m", "name": "send_email", "input": {}}
    mail = Mail()
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(
            store, Agent(FakeModel(Reply([use], "tool_use", {}))), mail, Policy()
        ) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "request", "send it")
        interaction = await wait_for_approval(runtime)
        await runtime.steer(turn.id, "check", "ready?")
        events = await until_done(runtime)
        assert events[-1].type == "turn.failed"
        assert not (await runtime.snapshot("s")).interactions
        assert [e.data["id"] for e in events if e.type == "interaction.resolved"] == [
            interaction
        ]
        with pytest.raises(InteractionAlreadyAnswered):
            await runtime.respond(interaction, "late", {"decision": "approve"})
        assert not mail.sent


async def answer_once(directory: Path, card: str, decision: str) -> None:
    async with SQLiteStore(directory, Clock()) as store:
        runtime = Runtime(store, ChatAgent(FakeModel()), Mail(), Policy())
        await runtime.respond(card, "phone", {"decision": decision})


if __name__ == "__main__":
    asyncio.run(answer_once(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
