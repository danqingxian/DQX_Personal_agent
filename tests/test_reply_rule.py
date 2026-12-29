"""The request must not recommend a tool it does not carry."""

import json
import re
from pathlib import Path
from typing import Any

import httpx

from dqx.app import items, timers
from dqx.app.watches import Watches
from dqx.hands.tools import Tools
from dqx.harness.context import Context, build
from dqx.harness.executor import Registry
from dqx.harness.skills import Skills
from dqx.runtime.types import Replay, ToolCall, ToolOutcome
from tests.test_fold import message, text

REPLY = {"track_reply", "revise_reply"}


class Mail:
    def __init__(self) -> None:
        self.definitions: list[dict[str, Any]] = [
            {"name": name, "description": "", "input_schema": {"type": "object"}}
            for name in ("mail_search", "mail_changes", "mail_read")
        ]

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        return ToolOutcome("{}")


def request(http: httpx.AsyncClient, path: Path, *, mail: bool, allow: bool) -> Context:
    sources = Registry(Tools(http, path), *([Mail()] if mail else []))
    tools = Registry(sources, Watches(sources), timers.Timers(), items.Items("dqx"))
    names = set(tools.providers) - {"mail_changes"}
    if not mail or not allow:
        names -= REPLY
    return build(
        [message(1, "user", text("Tell me if nobody replies by Friday"))],
        "a",
        [d for d in tools.definitions if d["name"] in names],
        clock=True,
    )


def mentioned(context: Context) -> set[str]:
    body = context.system + json.dumps(context.tools)
    return {name for name in REPLY if re.search(rf"\b{name}\b", body)}


async def test_the_rule_follows_the_tools_through_disconnect_and_reconnect(
    tmp_path: Path,
) -> None:
    async with httpx.AsyncClient() as http:
        for connected in (True, False, True):
            context = request(http, tmp_path, mail=connected, allow=True)
            assert mentioned(context) == (REPLY if connected else set())
            assert ("no mailbox is available" in context.system) is not connected


async def test_an_assistant_without_permission_is_not_told_the_mailbox_is_missing(
    tmp_path: Path,
) -> None:
    async with httpx.AsyncClient() as http:
        context = request(http, tmp_path, mail=True, allow=False)
    assert not mentioned(context)
    assert "can look up mail now" in context.system


async def test_waiting_for_the_owner_carries_no_tool_advice() -> None:
    context = build([message(1, "user", text("ok"))], "a", None, clock=True)
    assert not mentioned(context)
    assert "reply arrives" not in context.system


async def test_skills_do_not_name_a_tool_that_may_be_missing() -> None:
    skills = Skills(Path(__file__).parents[1] / "dqx" / "skills")
    skills.load_index()
    for path in skills.paths.values():
        assert not REPLY & set(re.findall(r"\w+", path.read_text()))
