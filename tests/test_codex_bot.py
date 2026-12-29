"""DQX's side of the Codex bot with a scripted Mac: steps come from events, the turn waits
for the Mac and wakes, Codex's DQX tool calls go through the gate, and a step that broke
off or never came fails the turn."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest

from dqx.app.main import Team
from dqx.hands.remote import Work
from dqx.harness.codex import HELD, INTERRUPTED, LIMIT, CodexAgent
from dqx.harness.executor import Registry
from dqx.harness.policy import Policy
from dqx.link.relay import Offline
from dqx.runtime.types import Agent, Event, Records, Replay, ToolCall, ToolOutcome, Turn
from tests.test_computers import DQX, dqx, paired
from tests.test_park import until
from tests.test_runtime import Clock, until_done

DEVICE = "d-mac"
ON = f"computer:{DEVICE}"


@dataclass
class Steps:
    """A Mac that answers each step with `answer(id, params)`; Offline while down."""

    answer: Callable[[str, dict[str, Any]], Work]
    up: bool = True
    asked: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    queried: list[str] = field(default_factory=list)

    def online(self) -> bool:
        return self.up

    async def start(
        self, id: str, kind: str, params: dict[str, Any], wait: float
    ) -> Work:
        assert kind == "codex"
        if not self.up:
            raise Offline
        self.asked.append((id, params))
        return self.answer(id, params)

    async def get(self, id: str) -> Work:
        self.queried.append(id)
        params = dict(self.asked).get(id)
        return self.answer(id, params) if params is not None else Work("missing")


def final(text: str) -> Work:
    return Work("done", {"kind": "final", "text": text})


@dataclass
class Tools:
    """DQX's own `recall` and `remember`, counting their runs."""

    runs: list[str] = field(default_factory=list)

    @property
    def definitions(self) -> list[dict[str, Any]]:
        schema = {"type": "object", "properties": {}}
        return [
            {"name": name, "description": f"{name}.", "input_schema": schema}
            for name in ("remember", "recall")
        ]

    def replay(self, name: str) -> Replay:
        return Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        self.runs.append(call.name)
        return ToolOutcome(f"{call.name} ok")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None


def tool(id: str, name: str = "remember") -> Work:
    return Work("done", {"kind": "tool", "id": id, "name": name, "arguments": {}})


@asynccontextmanager
async def codex_bot(
    tmp_path: Path, steps: Steps, tools: Tools | None = None, *, schedule: bool = True
) -> AsyncIterator[DQX]:
    """DQX with iris as a Codex bot on a paired Mac, the gate on, the runtime running."""
    tools = tools or Tools()
    async with dqx(tmp_path, None) as b:
        await paired(b.store, DEVICE)
        body = {"request_id": "codex", "bot": {"harness": "codex", "computer": DEVICE}}
        (await b.client.patch("/api/bots/iris", json=body)).raise_for_status()

        def build(queued: dict[str, Any]) -> tuple[Agent, Registry]:
            registry = Registry(tools)
            bot = queued["bot"]
            offered = [d for d in registry.definitions if d["name"] in bot["tools"]]
            return CodexAgent(
                steps,
                queued["computer"]["id"],
                bot,
                offered,
                clock=b.store.clock,
                revoked=b.computers.revoked,
            ), registry

        team = Team(b.store, build)
        b.runtime.agent = team
        b.runtime.executor = team
        b.runtime.gate = Policy(frozenset({"recall", "remember"}))
        async with b.runtime if schedule else nullcontext():
            yield b


async def turn_events(b: DQX, kind: str) -> list[Event]:
    return [e for e in await b.store.events_after("s", 0) if e.type == kind]


async def test_a_message_becomes_one_step_and_its_answer_the_reply(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda id, params: final("你好呀"))
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "你好")
        events = await until_done(b.runtime)
        [message] = [e for e in await turn_events(b, "message.committed")][:1]
        [step] = await turn_events(b, "harness.step")
    assert events[-1].type == "turn.succeeded"
    assert [e.data for e in events if e.type == "turn.tainted"] == [
        {"reason": "harness"}
    ]
    [(id, params)] = steps.asked
    assert step.data == {
        "id": f"{step.turn}:{message.id}",
        "through": message.id,
        "deadline": Clock.time + LIMIT,
    }
    assert id == step.data["id"]
    assert params == {
        "key": f"iris:s:{step.thread}",
        "turn": step.turn,
        "bot": "iris",
        "persona": params["persona"],
        "messages": ["你好"],
        "results": [],
        "tools": [
            {
                "name": "recall",
                "description": "recall.",
                "input_schema": params["tools"][0]["input_schema"],
            },
            {
                "name": "remember",
                "description": "remember.",
                "input_schema": params["tools"][1]["input_schema"],
            },
        ],
    }
    replies = [e.data["content"] for e in events if e.type == "message.committed"]
    assert replies[-1] == [{"type": "text", "text": "你好呀"}]


async def test_codex_calls_a_dqx_tool_through_the_gate_and_gets_its_result(
    tmp_path: Path,
) -> None:
    def answer(id: str, params: dict[str, Any]) -> Work:
        return final("记好了") if params["results"] else tool("exec-1")

    steps, tools = Steps(answer), Tools()
    async with asyncio.timeout(10), codex_bot(tmp_path, steps, tools) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "记一下")
        # A harness turn is judged as tainted: remember asks first.
        card = await until(b.runtime, "interaction.requested")
        assert card.data["prompt"]["name"] == "remember"
        assert tools.runs == []
        await b.runtime.respond(card.data["id"], "yes", {"decision": "approve"})
        events = await until_done(b.runtime, card.id)
        [requested] = await turn_events(b, "tool.requested")
    assert events[-1].type == "turn.succeeded"
    assert tools.runs == ["remember"]
    assert requested.data["call_id"] == "exec-1"
    assert (
        requested.data["execution_id"] == uuid5(NAMESPACE_URL, f"{turn.id}:exec-1").hex
    )
    assert [params["results"] for _, params in steps.asked] == [
        [],
        [
            {
                "id": "exec-1",
                "name": "remember",
                "content": "remember ok",
                "is_error": False,
            }
        ],
    ]
    assert [params["messages"] for _, params in steps.asked] == [["记一下"], []]


async def test_an_offline_mac_parks_the_turn_until_it_says_hello(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda id, params: final("回来了"), up=False)
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "在吗")
        waiting = await until(b.runtime, "turn.waiting")
        assert waiting.data == {
            "kind": "signal",
            "on": ON,
            "deadline": Clock.time + LIMIT,
            "interaction": None,
        }
        assert steps.asked == []
        steps.up = True
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
        assert len(await turn_events(b, "harness.step")) == 1
    assert events[-1].type == "turn.succeeded"
    assert len(steps.asked) == 1


async def test_a_change_while_offline_goes_with_the_first_dispatch(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda *_: final("明天再做"), up=False)
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        first, _ = await b.runtime.submit("s", "main", "ask", "今天上线后跑 A 的测试")
        waiting = await until(b.runtime, "turn.waiting")
        changed, created = await b.runtime.submit(
            "s", "main", "change", "改到明天，今天别跑"
        )
        assert not created and changed.id == first.id and not steps.asked
        steps.up = True
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
        [sent] = await turn_events(b, "harness.dispatched")
        [change] = [
            e
            for e in events
            if e.type == "signal.consumed" and e.data["kind"] == "steer"
        ]
    assert [p["messages"] for _, p in steps.asked] == [
        ["今天上线后跑 A 的测试", "改到明天，今天别跑"]
    ]
    assert change.id < sent.id
    assert events[-1].type == "turn.succeeded"


@pytest.mark.parametrize("cancel", [False, True])
async def test_a_correction_queued_immediately_before_the_dispatch_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    steps = Steps(lambda *_: final("收到"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        inbox = b.store.inbox
        inserted = False

        async def interrupt(turn: Turn, *, if_empty: Records = ()) -> bool:
            nonlocal inserted
            if if_empty and not inserted:
                inserted = True
                await b.runtime.steer(turn.id, "change", "先只看计划")
                if cancel:
                    await b.runtime.cancel(turn.id, "stop")
            return await inbox(turn, if_empty=if_empty)

        monkeypatch.setattr(b.store, "inbox", interrupt)
        await b.runtime.submit("s", "main", "ask", "今天跑测试")
        if cancel:
            await until(b.runtime, "turn.cancelled")
        else:
            await until_done(b.runtime)
        sent = await turn_events(b, "harness.dispatched")
    if cancel:
        assert not sent and not steps.asked
    else:
        assert len(sent) == 1
        assert [p["messages"] for _, p in steps.asked] == [["今天跑测试", "先只看计划"]]


async def test_a_running_step_is_asked_again_by_the_same_id_after_a_wake(
    tmp_path: Path,
) -> None:
    answers = iter([Work("running"), final("好了")])
    steps = Steps(lambda id, params: next(answers))
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "慢慢来")
        waiting = await until(b.runtime, "turn.waiting")
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
    assert events[-1].type == "turn.succeeded"
    [(first, _)] = steps.asked
    assert steps.queried == [first]


async def test_a_mac_forgetting_accepted_work_cannot_trigger_a_second_start(
    tmp_path: Path,
) -> None:
    class Erased(Steps):
        async def get(self, id: str) -> Work:
            self.queried.append(id)
            return Work("missing")

    answers = iter([Work("running"), final("重复执行")])
    steps = Erased(lambda *_: next(answers))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "改文件")
        waiting = await until(b.runtime, "turn.waiting")
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
    assert len(steps.asked) == 1
    assert (
        events[-1].type == "turn.failed"
        and "核实" in events[-1].data["error"]["message"]
    )


async def test_a_lost_step_fails_the_turn_and_is_not_redone(tmp_path: Path) -> None:
    steps = Steps(lambda id, params: Work("lost"))
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "改代码")
        events = await until_done(b.runtime)
    assert events[-1].data["error"] == {
        "code": "harness_interrupted",
        "message": INTERRUPTED,
    }
    assert len(steps.asked) == 1


async def test_codex_errors_and_a_missed_deadline_fail_the_turn(
    tmp_path: Path,
) -> None:
    error = {"kind": "error", "message": "Codex 想在 Mac 上做超出权限的事，已拒绝：rm"}
    steps = Steps(lambda id, params: Work("done", error), up=False)
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "first", "做点事")
        waiting = await until(b.runtime, "turn.waiting")
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time += LIMIT
        b.runtime.wake()
        failed = await until_done(b.runtime, waiting.id)
        assert failed[-1].data["error"]["code"] == "computer_offline"
        steps.up = True
        await b.runtime.submit("s", "main", "second", "再试")
        events = await until_done(b.runtime, failed[-1].id)
    assert events[-1].data["error"] == {
        "code": "codex_failed",
        "message": error["message"],
    }


async def test_a_steer_while_codex_waits_on_a_tool_goes_with_its_result(
    tmp_path: Path,
) -> None:
    def answer(id: str, params: dict[str, Any]) -> Work:
        if not params["results"]:
            return tool("exec-1")
        return final("结果和插话：" + " ".join(params["messages"]))

    steps = Steps(answer)
    async with asyncio.timeout(10), codex_bot(tmp_path, steps) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "记一下")
        card = await until(b.runtime, "interaction.requested")
        await b.runtime.steer(turn.id, "steer", "用英文")
        steered = await until(b.runtime, "signal.received", card.id)
        held = await until(b.runtime, "turn.waiting", steered.id)
        await b.runtime.respond(card.data["id"], "yes", {"decision": "approve"})
        events = await until_done(b.runtime, held.id)
        replies = [
            e.data["content"]
            for e in await turn_events(b, "message.committed")
            if e.data["role"] == "assistant"
        ]
    assert events[-1].type == "turn.succeeded"
    assert replies[1] == [{"type": "text", "text": HELD}]
    assert replies[-1] == [{"type": "text", "text": "结果和插话：用英文"}]
    [_, (_, params)] = steps.asked
    assert params["messages"] == ["用英文"]
    assert [r["id"] for r in params["results"]] == ["exec-1"]


async def test_online_at_expiry_never_sends_a_stale_request(tmp_path: Path) -> None:
    steps = Steps(lambda *_: final("too late"), up=False)
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "旧任务")
        waiting = await until(b.runtime, "turn.waiting")
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time += LIMIT
        steps.up = True
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
    assert not steps.asked
    assert events[-1].type == "turn.failed"


async def test_timeout_after_dispatch_does_not_claim_nothing_happened(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda *_: Work("running"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "帮我改文件")
        waiting = await until(b.runtime, "turn.waiting")
        steps.up = False
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time += LIMIT
        b.runtime.wake()
        events = await until_done(b.runtime, waiting.id)
    assert events[-1].data["error"]["code"] == "codex_failed"
    assert "没交给" not in events[-1].data["error"]["message"]


async def test_missing_done_signal_rechecks_the_same_work(tmp_path: Path) -> None:
    answers = iter([Work("running"), final("好了")])
    steps = Steps(lambda *_: next(answers))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "慢慢来")
        waiting = await until(b.runtime, "turn.waiting")
        clock = b.store.clock
        assert isinstance(clock, Clock)
        assert clock.now() < waiting.data["deadline"] < clock.now() + LIMIT
        clock.time = waiting.data["deadline"]
        b.runtime.wake()
        events = await until_done(b.runtime, waiting.id)
    assert events[-1].type == "turn.succeeded"
    [(first, _)] = steps.asked
    assert steps.queried == [first]


async def test_revocation_ends_a_parked_turn_immediately(tmp_path: Path) -> None:
    steps = Steps(lambda *_: final("unreachable"), up=False)
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "别等了")
        waiting = await until(b.runtime, "turn.waiting")
        await b.computers.revoke("remove", DEVICE)
        events = await until_done(b.runtime, waiting.id)
    assert not steps.asked
    assert events[-1].type == "turn.failed"
    assert "撤销" in events[-1].data["error"]["message"]


async def test_waiting_for_approval_does_not_reset_the_mac_deadline(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda *_: tool("memo"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "first", "记下来")
        card = await until(b.runtime, "interaction.requested")
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time += LIMIT - 1
        steps.up = False
        await b.runtime.respond(card.data["id"], "yes", {"decision": "approve"})
        waiting = await until(b.runtime, "turn.waiting", card.id)
        while waiting.data["kind"] != "signal":
            waiting = await until(b.runtime, "turn.waiting", waiting.id)
        assert waiting.data["deadline"] == clock.now() + 1
        clock.time += 1
        steps.up = True
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
    assert events[-1].type == "turn.failed"
    assert len(steps.asked) == 1


@pytest.mark.parametrize("outcome", ["success", "error", "expired"])
async def test_timeout_distinguishes_a_finished_tool_from_an_expired_proposal(
    tmp_path: Path, outcome: str
) -> None:
    clock: Clock

    class Slow(Tools):
        async def start(self, call: ToolCall) -> ToolOutcome:
            result = await super().start(call)
            if call.call_id == "second":
                clock.time += 2
                if outcome == "error":
                    return ToolOutcome("Write failed", True)
            return result

    steps = Steps(lambda _, p: tool("second" if p["results"] else "first"))
    tools = Slow()
    async with codex_bot(tmp_path, steps, tools, schedule=False) as b:
        assert isinstance(b.store.clock, Clock)
        clock = b.store.clock
        turn, _ = await b.runtime.submit("s", "main", "ask", "记两件事")
        await b.runtime._execute(turn)
        # An earlier success in the same turn must not describe the next call.
        (first,) = (await b.store.snapshot("s")).interactions
        await b.runtime.respond(first["id"], "yes1", {"decision": "approve"})
        await b.runtime._execute(turn)
        (second,) = (await b.store.snapshot("s")).interactions
        if outcome == "expired":
            clock.time = second["deadline"] + 3600
        else:
            clock.time = second["deadline"] - 1
            await b.runtime.respond(second["id"], "yes2", {"decision": "approve"})
        await b.runtime._execute(turn)
        [failure] = await turn_events(b, "turn.failed")
    assert len(steps.asked) == 2
    assert tools.runs == ["remember"] * (1 if outcome == "expired" else 2)
    message = failure.data["error"]["message"]
    if outcome == "success":
        assert "操作已成功" in message and "不要重复" in message
    elif outcome == "expired":
        assert "没有执行" in message
    else:
        assert "先核对" in message and "已成功" not in message


async def test_codex_approval_expires_with_the_turn(tmp_path: Path) -> None:
    tools = Tools()
    steps = Steps(lambda *_: tool("memo"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps, tools) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "记下来")
        card = await until(b.runtime, "interaction.requested")
        assert card.data["deadline"] == turn.created_at + LIMIT
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time = card.data["deadline"]
        b.runtime.wake()
        events = await until_done(b.runtime, card.id)
        assert not (await b.store.snapshot("s")).interactions
    assert events[-1].type == "turn.failed"
    assert not tools.runs


async def test_revocation_retires_a_codex_tool_approval(tmp_path: Path) -> None:
    tools = Tools()
    steps = Steps(lambda *_: tool("memo"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps, tools) as b:
        await b.runtime.submit("s", "main", "ask", "记下来")
        card = await until(b.runtime, "interaction.requested")
        await until(b.runtime, "turn.waiting", card.id)
        await b.computers.revoke("remove", DEVICE)
        events = await until_done(b.runtime, card.id)
        assert not (await b.store.snapshot("s")).interactions
    assert events[-1].type == "turn.failed"
    assert "撤销" in events[-1].data["error"]["message"]
    assert not tools.runs


async def test_revocation_between_approval_and_dispatch_blocks_the_call(
    tmp_path: Path,
) -> None:
    tools = Tools()
    steps = Steps(lambda *_: tool("memo"))
    async with codex_bot(tmp_path, steps, tools, schedule=False) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "记下来")
        await b.runtime._execute(turn)
        (card,) = (await b.store.snapshot("s")).interactions
        await b.runtime.respond(card["id"], "yes", {"decision": "approve"})
        await b.computers.revoke("remove", DEVICE)
        await b.runtime._execute(turn)
        assert not tools.runs
        assert await turn_events(b, "turn.failed")


@pytest.mark.parametrize("end", ["revoke", "deadline", "valid", "confirmed"])
async def test_reconciliation_cannot_restart_work_after_the_mac_grant_ends(
    tmp_path: Path, end: str
) -> None:
    class LostReceipt(Tools):
        async def start(self, call: ToolCall) -> ToolOutcome:
            self.runs.append(call.name)
            if len(self.runs) == 1:
                raise ConnectionError("Receipt lost after dispatch")
            return ToolOutcome("ok")

    tools = LostReceipt()
    steps = Steps(lambda _, p: final("好了") if p["results"] else tool("memo"))
    async with codex_bot(tmp_path, steps, tools, schedule=False) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "记一下")
        await b.runtime._execute(turn)
        (approval,) = (await b.store.snapshot("s")).interactions
        await b.runtime.respond(approval["id"], "approve", {"decision": "approve"})
        await b.runtime._execute(turn)
        await b.runtime._execute(turn)
        (card,) = (await b.store.snapshot("s")).interactions
        assert card["kind"] == "reconcile"
        if end in {"revoke", "confirmed"}:
            await b.computers.revoke("forget", DEVICE)
        elif end == "deadline":
            clock = b.store.clock
            assert isinstance(clock, Clock)
            clock.time = approval["deadline"]
        decision = "happened" if end == "confirmed" else "did_not_happen"
        await b.runtime.respond(card["id"], "confirm", {"decision": decision})
        await b.runtime._execute(turn)
        [result] = await turn_events(b, "tool.result")
        assert not (await b.store.snapshot("s")).interactions
    assert tools.runs == ["remember"] * (2 if end == "valid" else 1)
    assert result.data["state"] == (
        "SUCCEEDED" if end in {"valid", "confirmed"} else "FAILED"
    )
    assert len(steps.asked) == (2 if end == "valid" else 1)


@pytest.mark.parametrize("end", ["revoke", "deadline"])
async def test_a_late_reply_cannot_start_even_a_silent_read(
    tmp_path: Path, end: str
) -> None:
    class Late(Steps):
        async def start(
            self, id: str, kind: str, params: dict[str, Any], wait: float
        ) -> Work:
            if end == "revoke":
                await b.computers.revoke("forget", DEVICE)
            else:
                assert isinstance(clock, Clock)
                clock.time += 1
            return tool("lookup", "recall")

    tools = Tools()
    steps = Late(lambda *_: final("unreachable"), up=False)
    async with codex_bot(tmp_path, steps, tools, schedule=False) as b:
        turn, _ = await b.runtime.submit("s", "main", "ask", "查下之前的安排")
        await b.runtime._execute(turn)
        clock = b.store.clock
        assert isinstance(clock, Clock)
        clock.time += LIMIT - 1
        steps.up = True
        await b.runtime.signal(ON)
        await b.runtime._execute(turn)
        assert await turn_events(b, "turn.failed")
        assert not tools.runs
        assert not await turn_events(b, "tool.requested")


async def test_thread_ids_with_separators_cannot_join_private_sessions(
    tmp_path: Path,
) -> None:
    steps = Steps(lambda *_: final("好"))
    async with codex_bot(tmp_path, steps, schedule=False) as b:
        for session, thread in (("a:b", "c"), ("a", "b:c"), ("a:b", "c")):
            turn, _ = await b.runtime.submit(
                session, thread, str(len(steps.asked)), "你好"
            )
            await b.runtime._execute(turn)
    one, two, same = [p["key"] for _, p in steps.asked]
    assert one == same and one != two


async def test_reconnect_retries_only_an_id_missing_from_the_mac_log(
    tmp_path: Path,
) -> None:
    attempts: list[tuple[str, dict[str, Any]]] = []

    class LostRequest(Steps):
        async def start(
            self, id: str, kind: str, params: dict[str, Any], wait: float
        ) -> Work:
            attempts.append((id, params))
            if len(attempts) == 1:
                self.up = False
                raise Offline
            return await super().start(id, kind, params, wait)

    steps = LostRequest(lambda *_: final("收到"))
    async with asyncio.timeout(5), codex_bot(tmp_path, steps) as b:
        await b.runtime.submit("s", "main", "ask", "旧消息")
        waiting = await until(b.runtime, "turn.waiting")
        steps.up = True
        await b.runtime.signal(ON)
        events = await until_done(b.runtime, waiting.id)
    assert events[-1].type == "turn.succeeded"
    assert steps.queried == [attempts[0][0]]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
