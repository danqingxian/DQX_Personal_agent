"""The page tells the owner what the gate does, so each line it says is checked here.

web/src/asks.json names the tools whose gate rule asks even when nothing outside has
been read. Scrolling and screenshots are left unnamed (an empty phrase): on a host the
bot lists they are only looking, and the gate lets them through. 设置 › 权限 reads the
same table and adds three lines of its own; each is driven through Policy.decide below.
"""

import json
from pathlib import Path

from dqx.harness import policy
from dqx.harness.policy import RULES, Policy
from dqx.runtime.types import Replay, ToolCall, Turn, TurnStatus
from tests.test_fold import event

TABLE = Path(__file__).resolve().parent.parent / "web" / "src" / "asks.json"
TURN = Turn("a", "s", "t", "key", TurnStatus.RUNNING, 1, 100, 100)
# A turn whose window holds a summary of outside content: the gate's tainted column applies.
OUTSIDE = [event(1, "context.compacted", through=0, summary="page", tainted=True)]


def decide(name: str, history: list, **args: object) -> object:
    return Policy().decide(
        ToolCall("id", "a", "tool", name, dict(args), Replay.NEVER), TURN, history
    )


def test_the_page_names_every_tool_that_always_asks() -> None:
    table = json.loads(TABLE.read_text(encoding="utf-8"))
    assert set(table) == {name for name, rule in RULES.items() if rule.clean == "ask"}
    assert all(isinstance(v, str) for v in table.values())
    assert {name for name, v in table.items() if not v} == policy._VIEW_ACTIONS


def test_what_the_page_names_never_runs_unasked() -> None:
    # 设置 › 权限: 发信、盯回信、改日历、在网页上操作、定时做事、盯变化、跑命令 → 每次先问你
    table = json.loads(TABLE.read_text(encoding="utf-8"))
    for name, said in table.items():
        if said:
            assert decide(name, []) != "allow", name
            assert decide(name, OUTSIDE) != "allow", name


def test_nothing_outward_runs_unasked_after_outside_content() -> None:
    # 设置 › 权限: 读过网页、邮件这些外面的内容以后，往外做的事 → 先问你
    # (the next line on the page names the exception: hosts the bot lists, tested in test_taint.py)
    for name, rule in RULES.items():
        if rule.outward:
            assert decide(name, OUTSIDE) != "allow", name


def test_commands_and_forgetting_stop_after_outside_content() -> None:
    # 设置 › 权限: 读过外面的内容以后，跑命令、删记忆 → 不做
    for name in ("shell", "python", "forget"):
        assert decide(name, OUTSIDE) == "deny", name
        assert decide(name, OUTSIDE, command="ls", code="1", id="m1") == "deny", name
