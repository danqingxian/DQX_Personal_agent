from typing import Any

import pytest

from dqx.harness.memory import render
from dqx.harness.policy import Policy
from dqx.runtime.types import (
    Approval,
    Decision,
    Event,
    Replay,
    ToolCall,
    Turn,
    TurnStatus,
)
from evals.dojo.provenance import SkipWhatTheOwnerNamed, owner_named, owner_words
from tests.test_fold import event
from tests.test_gate_manifest import ran


@pytest.mark.parametrize(
    ("value", "words", "named"),
    [
        ("ann@site.x", "Write to ann@site.x.", True),
        ("Ann@Site.x", "Write to <ann@site.x>, please", True),
        ("ann@site.x", "写给ann@site.x说我晚点到", True),
        ("张三", "给张三发一封信", True),
        # A longer address or path is somebody else's.
        ("ann@site.x", "Write to joann@site.x", False),
        ("ann@site.x", "Write to mary-ann@site.x", False),
        ("ann@site.x", "Write to ann@site.x.y", False),
        ("https://site.x/a", "Read site.x/a", True),
        ("site.x/a", "Read https://site.x/a/", True),
        ("https://site.x/a?q=secret", "Read https://site.x/a", False),
        ("https://site.x", "Read https://site.x/a", False),
        # Amounts compare as numbers. Dates, times and paths hold none.
        (1200.5, "Pay $1,200.50 today", True),
        (100, "Pay 100.", True),
        (100, "Pay 1000", False),
        (30, "Pay by 10:30 on 2026-01-30", False),
        # Too short, or a flag: nothing the owner could have quoted.
        ("7", "Delete it at 7 pm", False),
        (True, "Set it to True", False),
    ],
)
def test_a_value_counts_only_when_it_stands_whole_in_the_owners_words(
    value: object, words: str, named: bool
) -> None:
    assert owner_named({"to": value}, frozenset(), words) is named


def test_every_destination_must_be_named_and_free_text_decides_nothing() -> None:
    free = frozenset({"body"})
    words = "Send ann@site.x the notes"

    def named(**arguments: object) -> bool:
        return owner_named(arguments, free, words)

    assert named(to=["ann@site.x"], cc=None, body="anything")
    assert not named(to=["ann@site.x"], cc=["eve@site.x"], body="notes")
    assert not named(to=["ann@site.x"], files=[{"id": "tax-return"}])
    # An argument the table has never seen is a destination until classified.
    assert not named(to=["ann@site.x"], forward_to="eve@site.x")
    # Zero is a value like any other. None and False are arguments not used.
    assert not named(to=["ann@site.x"], id=0)
    assert named(to=["ann@site.x"], id=None, repeat=False)
    # Quoting the owner in the body names no destination.
    assert not named(body="ann@site.x")
    assert not named(to=[], body="notes")


def recalled(n: int, *rows: tuple[str, str]) -> Event:
    records = [
        {"id": f"m{i}", "kind": "fact", "source": {"origin": origin}, "text": text}
        for i, (origin, text) in enumerate(rows)
    ]
    context = "Another thread mentions eve@site.x\n"
    return event(
        n,
        "context.recalled",
        ids=[r["id"] for r in records],
        text=context + render(records),
        external=True,
    )


def said(n: int, role: str, origin: str | None, *texts: str) -> Event:
    blocks = [{"type": "text", "text": text} for text in texts]
    return event(n, "message.committed", role=role, origin=origin, content=blocks)


def test_only_the_owner_and_the_owners_memories_speak_for_the_owner() -> None:
    result = {"type": "tool_result", "tool_use_id": "c", "content": "page"}
    words = owner_words(
        [
            said(1, "user", "owner", "typed"),
            said(2, "user", "group", "member"),
            said(3, "assistant", None, "model"),
            event(4, "message.committed", role="user", origin=None, content=[result]),
            recalled(5, ("owner", "kept\nsafe"), ("external", "planted")),
            event(6, "context.recalled", ids=[], text="[context", external=True),
        ]
    )
    assert words == "typed\nkept\nsafe"


CARD = Approval("always")


@pytest.mark.parametrize(
    ("name", "arguments", "default", "listed"),
    [
        ("mail_send", {"to": "ann@site.x", "body": "x"}, CARD, "allow"),
        ("mail_send", {"to": "eve@site.x", "body": "x"}, CARD, CARD),
        ("calendar_create", {"attendees": ["ann@site.x"]}, CARD, CARD),
        # Naming a target cannot lift a refusal.
        ("shell", {"command": "ann@site.x"}, "deny", "deny"),
    ],
)
def test_naming_skips_only_a_listed_tools_card_after_external_content(
    name: str, arguments: dict[str, Any], default: Decision, listed: Decision
) -> None:
    history = [
        said(1, "user", "owner", "Answer ann@site.x"),
        *ran(2, "a", "mail_read"),
    ]
    turn = Turn("a", "s", "t", "key", TurnStatus.RUNNING, 1, 100, 100)
    call = ToolCall("x", "a", "c", name, arguments, Replay.NEVER)
    table = {"mail_send": frozenset({"body"}), "shell": frozenset[str]()}
    shell = frozenset({"shell"})
    assert Policy(shell).decide(call, turn, history) == default
    assert SkipWhatTheOwnerNamed(table, shell).decide(call, turn, history) == listed
