from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app import delegation, items, timers
from dqx.app.commands import setup
from dqx.app.job_fit import JobFit
from dqx.app.takeover import BrowserTools
from dqx.app.watches import Watches
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.context import build
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.harness.powers import Power, boundary, declared
from dqx.harness.skills import Skills
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_fold import event, message, result, text, use
from tests.test_items import OPEN, claim

STATEMENT = "You stop running when this reply ends."


def test_an_empty_tool_list_can_keep_no_promise() -> None:
    text = boundary({})
    for meaning in ("at a later time", "later conversation", "after this reply"):
        assert meaning in text.partition("So never")[0].partition("Nothing here")[2]


def test_a_tool_moves_its_power_from_missing_to_available() -> None:
    text = boundary(
        {
            "schedule": frozenset({Power.LATER, Power.TELL_OWNER}),
            "web_search": frozenset(),
        }
    )
    can, _, cannot = text.partition("Nothing here can")
    assert "To do anything at a later time, call schedule in this reply." in can
    assert "later time" not in cannot
    assert "web_search" not in text


def test_every_power_present_leaves_nothing_missing() -> None:
    assert "Nothing here can" not in boundary({"all": frozenset(Power)})


def test_an_undeclared_tool_leaves_nothing_ruled_out() -> None:
    known = {"schedule": frozenset({Power.LATER}), "web_search": frozenset[Power]()}
    text = boundary(known | {"mcp_4_home_lights": None})
    assert "To do anything at a later time, call schedule in this reply." in text
    assert "Nothing here can" not in text
    assert "mcp_4_home_lights" not in text
    # Declared to do nothing afterwards is an answer. Undeclared is not one.
    assert "Nothing here can" in boundary(known)


def test_what_holds_without_a_call_is_not_ruled_out() -> None:
    kept = {Power.REMEMBER: "What the user says stays here."}
    text = boundary({}, kept)
    assert "Nothing here can do anything at a later time" in text
    assert "What the user says stays here." in text
    assert "remember" not in text
    # A tool for it is the better answer.
    text = boundary({"remember": frozenset({Power.REMEMBER})}, kept)
    assert "call remember" in text
    assert "What the user says stays here." not in text


def test_a_misspelled_power_is_an_error() -> None:
    with pytest.raises(ValueError):
        declared({"name": "schedule", "powers": ["latr"]})


def installed(store: SQLiteStore, http: httpx.AsyncClient) -> Registry:
    """DQX's own tools, as dqx/app/main.py puts them together."""
    workspace = store.directory / "workspace"
    sources = Registry(Tools(http, workspace, web_search=True))
    return Registry(
        sources,
        BrowserTools(store, "dqx", [], vision=True),
        Watches(sources),
        delegation.Delegate(),
        MemoryTools(Memory(store)),
        JobFit(workspace),
        timers.Timers(),
        items.Items("dqx"),
        Skills(Path("dqx/skills")),
    )


async def test_every_tool_of_dqxs_own_says_what_it_can_do_or_is_known_not_to(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store, httpx.AsyncClient() as http:
        tools = installed(store, http).definitions
    assert {t["name"] for t in tools if declared(t) is None} == {
        "browser_click",
        "browser_type",
        "browser_select",
        "browser_steps",
        "delegate",
        "item_open",
        "track_reply",
        "revise_reply",
    }
    context = build([message(1, "user", text("hi"))], "a", tools, clock=True)
    assert "To remember anything for a later conversation, call remember" in (
        context.system
    )
    assert context.tools and len(context.tools) == len(tools)
    # A provider rejects a request with a key it does not know.
    assert all(
        tool.keys() == {"name", "description", "input_schema"} for tool in context.tools
    )


def test_the_statement_covers_an_assistant_without_tools_but_not_held_back_ones() -> (
    None
):
    history = [message(1, "user", text("remind me tomorrow"))]
    told = build(history, "a", [], clock=True).system
    assert "Nothing here can do anything at a later time" in told
    # DQX keeps the thread and saves facts from it whether or not a tool is offered.
    assert "remember anything" not in told
    assert STATEMENT not in build(history, "a", None, clock=True).system
    # Only the product chat sets the clock. A page helper does not talk to the owner.
    assert STATEMENT not in build(history, "a", []).system


def test_a_reply_whose_tool_phase_is_over_is_not_told_to_call_one() -> None:
    history = [message(1, "user", text("find my profile and remind me to update it"))]
    for i, call in enumerate(("first", "second")):
        asked = {"name": "read_file", "call_id": call, "execution_id": call}
        history += [
            message(2 + i * 3, "assistant", use(call) | {"name": "read_file"}),
            event(3 + i * 3, "tool.requested", arguments={"path": call}, **asked),
            message(4 + i * 3, "user", result(call, "missing") | {"is_error": True}),
        ]
    context = build(history, "a", timers.Timers().definitions, clock=True)
    assert context.tools is None and STATEMENT not in context.system


def test_an_assistant_without_reminders_is_not_told_to_offer_one() -> None:
    def system(*tools: str) -> str:
        offered = [{"name": name, "powers": []} for name in tools]
        return build([message(1, "user", text("hi"))], "a", offered, clock=True).system

    assert "unconditional reminder" in system("recall", "follow_up")
    assert "unconditional reminder" not in system("recall")


class Listening(FakeModel):
    """Keeps the instructions and tools of each request."""

    def __init__(self, *replies: str | Reply) -> None:
        super().__init__(*replies)
        self.asked: list[tuple[str, list[dict[str, Any]] | None]] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.asked.append((system, tools))
        async for part in super().stream(system, messages, tools):
            yield part


ROUTINE = {
    "type": "tool_use",
    "id": "r",
    "name": "schedule",
    "input": {"note": "review", "cron": "0 21 * * 0"},
}


@pytest.mark.parametrize("held", ["card", "item", "peer"])
async def test_held_back_tools_are_not_described_as_missing(
    tmp_path: Path, held: str
) -> None:
    """The card or the new item will still act, so "nothing here can" would be false."""
    first = {"card": [ROUTINE], "item": [OPEN], "peer": []}[held]
    model = Listening(*([Reply(first, "tool_use", {})] if first else []), "ok")
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        tools = Registry(timers.Timers(), items.Items("dqx"))
        agent = ChatAgent(
            model,
            tools.definitions,
            thread_context=lambda turn: items.context(store, turn),
        )
        runtime = Runtime(store, agent, tools, Policy())
        turn, _ = await runtime.submit("s", "main", "start", "every Sunday")
        run = await claim(runtime, turn.id)
        if held == "peer":
            await run.record("turn.tainted", {"reason": "peer"})
            await run.refresh()
        await agent.run(run)
        if held == "card":
            await runtime.steer(turn.id, "ask", "will it repeat?")
            await agent.run(await claim(runtime, turn.id))
    system, offered = model.asked[-1]
    assert offered is None and "cannot call tools" in system
    assert STATEMENT not in system
    assert all(STATEMENT in before for before, _ in model.asked[:-1])
