import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from dqx.app.main import Team, attach
from dqx.hands.remote import OFFLINE, Mac, RemoteTools, Unsettled
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.policy import Policy
from dqx.link.relay import Offline
from dqx.link.server import Relay
from dqx.link.tunnel import RemoteError
from dqx.model.client import Reply
from dqx.runtime.types import Approval, Replay, ToolCall, ToolState
from tests.fake import FakeModel
from tests.fake_mac import NOOP, manifest
from tests.test_computers import DQX, connected, dqx, offer_code
from tests.test_fold import event
from tests.test_items import claim
from tests.test_link import running, until
from tests.test_park import until as until_event
from tests.test_runtime import until_done

TOUCH = NOOP | {"name": "touch", "description": "Change a file.", "replay": "never"}


@pytest.fixture
async def relay() -> AsyncIterator[Relay]:
    relay = Relay()
    await relay.start()
    yield relay
    await relay.stop()


class Line:
    """A link that records what was sent and answers with `answer`."""

    def __init__(self, online: bool, answer: dict[str, Any] | None = None) -> None:
        self.up = online
        self.answer = answer or {}
        self.sent: list[str] = []

    def online(self, device: str) -> bool:
        return self.up

    async def call(
        self,
        device: str,
        method: str,
        params: dict[str, Any],
        timeout: float,  # noqa: ASYNC109 - the Link protocol's signature
    ) -> dict[str, Any]:
        self.sent.append(method)
        return self.answer


def noop(execution: str = "e1", name: str = "noop") -> ToolCall:
    return ToolCall(execution, "t", "call", name, {}, Replay.SAFE)


async def test_an_offline_mac_fails_the_call_without_sending() -> None:
    line = Line(online=False)
    tools = RemoteTools(Mac(line, "d-mac"), [NOOP, TOUCH])
    async with asyncio.timeout(5):
        for name in ("noop", "touch"):
            outcome = await tools.start(noop(name=name))
            assert (outcome.content, outcome.is_error) == (OFFLINE, True)
        assert await tools.query(noop()) is None
    assert line.sent == []
    assert [d["name"] for d in tools.definitions] == ["noop", "touch"]
    assert set(tools.definitions[0]) == {"name", "description", "input_schema"}
    assert (tools.replay("noop"), tools.replay("touch")) == (Replay.SAFE, Replay.NEVER)


@pytest.mark.parametrize(
    "answer",
    [
        {"state": "finished"},
        {"state": "done", "result": "ok"},
        {"state": "done", "result": {"content": "ok"}},
    ],
)
async def test_a_malformed_answer_is_an_error(answer: dict[str, Any]) -> None:
    tools = RemoteTools(Mac(Line(True, answer), "d-mac"), [NOOP])
    with pytest.raises(RemoteError) as error:
        async with asyncio.timeout(5):
            await tools.start(noop())
    assert error.value.code == "INVALID_RESPONSE"


@pytest.mark.parametrize("state", ["running", "lost", "stopped", "missing"])
async def test_work_sent_but_not_done_raises_for_recovery(state: str) -> None:
    line = Line(True, {"state": state})
    tools = RemoteTools(Mac(line, "d-mac"), [NOOP])
    async with asyncio.timeout(5):
        with pytest.raises(Unsettled):
            await tools.start(noop())
        assert await tools.query(noop()) is None
    assert line.sent == ["work.start", "work.get"]


async def test_a_mac_that_went_away_gets_nothing(tmp_path: Path, relay: Relay) -> None:
    async with asyncio.timeout(10), dqx(tmp_path, relay) as b:
        mac = await offer_code(b)
        async with connected(b, mac):
            tools = RemoteTools(b.computers.mac(mac.id), [NOOP])
            assert (await tools.start(noop("first"))).content == "ok"
        await until(lambda: not b.computers.online(mac.id))
        assert (await tools.start(noop("second"))).content == OFFLINE
        assert mac.started == ["first"]


def asking(name: str) -> Reply:
    call = {"type": "tool_use", "id": "call", "name": name, "input": {}}
    return Reply([call], "tool_use", {})


@pytest.mark.parametrize("replay", ["safe", "never"])
async def test_a_drop_after_sending(tmp_path: Path, relay: Relay, replay: str) -> None:
    """The Mac records the work, then the link drops before its answer arrives. A safe
    tool is asked again by id and gets the recorded result; a never tool is unknown."""
    tool = NOOP if replay == "safe" else TOUCH
    async with asyncio.timeout(15), dqx(tmp_path, relay) as b:
        mac = await offer_code(b)
        mac.manifest = manifest(NOOP, TOUCH)
        async with running(mac.run()):
            await until(lambda: b.computers.online(mac.id))
            remote = RemoteTools(b.computers.mac(mac.id), [NOOP, TOUCH])
            agent = ChatAgent(
                FakeModel(asking(tool["name"]), "done"), remote.definitions
            )
            b.runtime.agent, b.runtime.executor = agent, Registry(remote)
            turn, _ = await b.runtime.submit("s", "main", "ask", "go")
            mac.hold = asyncio.Event()
            first = await claim(b.runtime, turn.id)
            running_call = asyncio.create_task(agent.run(first))
            await until(lambda: mac.executions == 1)
            await relay.stop()
            with pytest.raises(ExceptionGroup) as dropped:
                await running_call
            assert dropped.value.subgroup(Offline) is not None
            await b.store.release(first.turn)
            if replay == "safe":
                mac.hold = None
                await relay.start()
                await until(lambda: b.computers.online(mac.id))
            await agent.run(await claim(b.runtime, turn.id))
        events = await b.store.events_after("s", 0)
    (requested,) = [e.data for e in events if e.type == "tool.requested"]
    settled = [e for e in events if e.type in ("tool.result", "tool.unknown")]
    assert mac.executions == 1
    if replay == "safe":
        assert mac.started == [requested["execution_id"]] * 2
        (result,) = [e.data for e in settled]
        assert result["state"] == ToolState.SUCCEEDED
        assert result["result"] == {"content": "ok", "is_error": False}
        assert events[-1].type == "turn.succeeded"
    else:
        assert mac.started == [requested["execution_id"]]
        assert [(e.type, e.data["state"]) for e in settled] == [
            ("tool.unknown", ToolState.UNKNOWN)
        ]
        assert events[-1].type == "turn.waiting"


async def test_the_gate_judges_a_mac_bound_bots_tools_by_the_snapshot(
    tmp_path: Path, relay: Relay
) -> None:
    model = FakeModel(asking("noop"), "done")
    async with asyncio.timeout(15), dqx(tmp_path, relay) as b, connected(b) as mac:
        await bind(b, "bind", mac.id)
        team = Team(b.store, builder(b, model))
        b.runtime.agent, b.runtime.executor, b.runtime.gate = team, team, Policy()
        async with b.runtime:
            await b.runtime.submit("s", "main", "first", "ping the Mac")
            card = await until_event(b.runtime, "interaction.requested")
            # DQX has no rule for noop, so the manifest's allow still asks when clean.
            assert card.data["prompt"] == {
                "name": "noop",
                "arguments": {},
                "policy": "always",
            }
            assert mac.executions == 0
            await b.runtime.respond(card.data["id"], "yes", {"decision": "approve"})
            await until_done(b.runtime, card.id)
            assert mac.executions == 1
            (ran,) = [
                e.data
                for e in await b.store.events_after("s", 0)
                if e.type == "tool.result"
            ]
            assert ran["result"] == {"content": "ok", "is_error": False}
        # After external content the default rule's tainted column wins: deny.
        tainted, _ = await b.runtime.submit("s", "mail", "third", "read my mail")
        history = await b.store.thread_events("s", "mail")
        assert Policy().decide(noop(), tainted, history) == Approval("always")
        history = [*history, event(10**9, "turn.tainted", tainted.id, reason="mail")]
        assert Policy().decide(noop(), tainted, history) == "deny"
        # Unbound, the next turn's snapshot has no computer, and the gate refuses
        # noop even though the Mac still offers it.
        await bind(b, "unbind", None)
        later, _ = await b.runtime.submit("s", "later", "second", "ping again")
        history = await b.store.thread_events("s", "later")
        assert Policy().decide(noop(), later, history) == "deny"
        assert mac.executions == 1


async def bind(b: DQX, request: str, computer: str | None) -> None:
    body = {"request_id": request, "bot": {"computer": computer}}
    (await b.client.patch("/api/bots/iris", json=body)).raise_for_status()


def builder(
    b: DQX, model: FakeModel
) -> Callable[[dict[str, Any]], tuple[ChatAgent, Registry]]:
    """main's build, cut down to the computer's part."""

    def build(queued: dict[str, Any]) -> tuple[ChatAgent, Registry]:
        tools, remote = attach(Registry(), queued.get("computer"), b.computers)
        allowed = set(queued["bot"]["tools"]) | remote
        agent = ChatAgent(
            model, lambda: [d for d in tools.definitions if d["name"] in allowed]
        )
        return agent, tools

    return build
