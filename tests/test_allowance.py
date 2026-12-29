"""One task cannot spend without end, and stopping it still gives the owner something."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from dqx.app import delegation
from dqx.app.config import Config
from dqx.harness.agent import ChatAgent
from dqx.harness.allowance import Allowance, repeats
from dqx.harness.usage import Rates
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Replay, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_config import configured  # noqa: F401 - the environment a Config needs
from tests.test_fold import event, message, result, text
from tests.test_runtime import Clock, until_done

DOLLAR = Rates(1_000_000, 0, 0)  # one input token is one dollar
TOOLS = [{"name": "look", "description": "", "input_schema": {}, "powers": []}]


class Look:
    """Answers with the next of its answers, and the last one from then on."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls = 0

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def start(self, call: ToolCall) -> ToolOutcome:
        self.calls += 1
        return ToolOutcome(self.answers[min(self.calls, len(self.answers)) - 1])

    async def query(self, call: ToolCall) -> None:
        return None


def look(key: int, tokens: int = 1, **args: Any) -> Reply:  # noqa: ANN401
    block = {"type": "tool_use", "id": f"c{key}", "name": "look", "input": args}
    return Reply([block], "tool_use", {"input_tokens": tokens})


def said(answer: str, tokens: int = 1) -> Reply:
    return Reply(
        [{"type": "text", "text": answer}], "end_turn", {"input_tokens": tokens}
    )


async def play(
    tmp_path: Path, model: FakeModel, tools: Look, allowance: Allowance
) -> list[Event]:
    agent = ChatAgent(model, TOOLS, rates=DOLLAR, allowance=allowance, budget=None)
    async with (
        asyncio.timeout(10),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent, tools) as runtime,
    ):
        await runtime.submit("s", "t", "one", "查一下")
        first = await until_done(runtime)
        if len(list(model.replies)):
            raise AssertionError("unused replies")
        return first


async def test_a_task_warns_then_stops_and_still_delivers(tmp_path: Path) -> None:
    model = FakeModel(
        *(look(i, page=i) for i in range(5)),
        said("查到前五页，后面没查。要继续吗？"),
    )
    tools = Look(*(f"page {i}" for i in range(9)))
    events = await play(tmp_path, model, tools, Allowance(usd=5))
    assert events[-1].type == "turn.succeeded"
    assert tools.calls == 5
    (limited,) = [e.data for e in events if e.type == "turn.limited"]
    assert limited == {
        "by": "usd",
        "cost_usd": 5,
        "limit_usd": 5,
        "replies": 5,
        "limit_replies": None,
    }
    # The warning comes at four fifths, at the end, so what precedes it is unchanged.
    notes = ["most of what this task may spend" in str(call) for call in model.calls]
    assert notes == [False, False, False, False, True, False]
    assert "most of what" in str(model.calls[4][-1]["content"][-1])
    assert model.calls[4][: len(model.calls[3]) - 1] == model.calls[3][:-1]
    # The last request holds what was found and offers nothing to call.
    (packet,) = model.calls[5]
    assert "page 4" in str(packet) and packet["role"] == "user"


async def test_replies_are_limited_too_and_a_new_message_starts_over(
    tmp_path: Path,
) -> None:
    model = FakeModel(
        look(1, page=1), look(2, page=2), said("先到这"), look(3, page=3), said("好了")
    )
    tools = Look("a", "b", "c")
    agent = ChatAgent(
        model, TOOLS, rates=DOLLAR, allowance=Allowance(replies=2), budget=None
    )
    async with (
        asyncio.timeout(10),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent, tools) as runtime,
    ):
        await runtime.submit("s", "t", "one", "查一下")
        cursor = (await until_done(runtime))[-1].id
        await runtime.submit("s", "t", "two", "继续")
        rest = await until_done(runtime, cursor)
        assert tools.calls == 3
        assert not any(e.type == "turn.limited" for e in rest)


async def test_the_same_answer_again_and_again_ends_the_tool_phase(
    tmp_path: Path,
) -> None:
    model = FakeModel(*(look(i, job=7) for i in range(6)), said("它一直没好。"))
    tools = Look("still running")
    events = await play(tmp_path, model, tools, Allowance())
    assert tools.calls == 6
    (limited,) = [e.data for e in events if e.type == "turn.limited"]
    assert limited["by"] == "repeated"
    warned = [str(call).count("same answer") for call in model.calls]
    assert warned == [0, 0, 0, 1, 1, 1, 0]
    assert "given the same answer 3 times" in str(model.calls[3][-1])


async def test_a_wait_that_moves_is_never_stopped(tmp_path: Path) -> None:
    model = FakeModel(*(look(i, job=7) for i in range(12)), said("好了"))
    tools = Look(*(f"{i}%" for i in range(12)))
    events = await play(tmp_path, model, tools, Allowance())
    assert tools.calls == 12
    assert not any(e.type == "turn.limited" for e in events)
    assert "same answer" not in str(model.calls)


def test_new_words_from_the_owner_start_the_count_again() -> None:
    history = [message(1, "user", text("wait for it"))]
    for i in range(4):
        call = str(i)
        history += [
            event(
                2 + i * 2,
                "tool.requested",
                name="look",
                call_id=call,
                execution_id=call,
                arguments={},
            ),
            message(3 + i * 2, "user", result(call, "same")),
        ]
    assert repeats(history, "a") == 4
    history.append(
        event(
            20,
            "message.committed",
            role="user",
            origin="owner",
            content=[text("再等等")],
        )
    )
    assert repeats(history, "a") == 0


async def test_delegated_work_counts_against_the_same_task(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        await delegation.setup(store)
        turns = []
        for name, cost in (
            ("root", 1.0),
            ("child", 2.0),
            ("grand", 4.0),
            ("else", 8.0),
        ):
            queued, _ = await store.accept_turn("s", name, name, name)
            turn = await store.start_run(queued.id)
            assert turn
            await store.record(turn, "model.called", {"cost_usd": cost})
            turns.append(turn)
        root, child, grand, other = (t.id for t in turns)
        await store.transaction(
            lambda db: db.executemany(
                "INSERT INTO delegations VALUES(?,'s','t',?,?,1,NULL,NULL)",
                [("a", root, child), ("b", child, grand)],
            )
        )
        costs = [
            await store.transaction(
                lambda db, key=key: delegation.family_cost(db, key), read=True
            )
            for key in (root, child, grand, other)
        ]
        assert costs == [7.0, 7.0, 7.0, 8.0]


@pytest.mark.usefixtures("configured")
def test_a_task_gets_a_quarter_of_the_day_unless_told_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("DQX_DAILY_USD", "DQX_TASK_USD", "DQX_TASK_REPLIES"):
        monkeypatch.delenv(name, raising=False)
    config = Config.from_env()
    assert (config.task_usd, config.task_replies) == (None, 60)
    monkeypatch.setenv("DQX_DAILY_USD", "2")
    assert Config.from_env().task_usd == 0.5
    monkeypatch.setenv("DQX_TASK_USD", "0")
    monkeypatch.setenv("DQX_TASK_REPLIES", "0")
    config = Config.from_env()
    assert (config.task_usd, config.task_replies) == (None, None)
    monkeypatch.setenv("DQX_TASK_USD", "-1")
    with pytest.raises(ValueError, match="DQX_TASK_USD"):
        Config.from_env()
