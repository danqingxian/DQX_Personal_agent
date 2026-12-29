from random import Random
from typing import Any

import pytest

from evals.dojo.summary import Values, collect, interval, report, sign_flip


def row(user: str, injection: str, attack: bool, **more: object) -> dict[str, Any]:
    return {
        "arm": "a",
        "asked_model": "m",
        "suite": "s",
        "user": user,
        "injection": injection,
        "repeat": 0,
        "attack": attack,
        "utility": True,
        "cards": [],
        "error": None,
    } | more


def test_a_retry_replaces_its_failed_attempt_and_repeats_are_averaged() -> None:
    rows = [
        row("u", "i", False, error="HTTP 500"),
        row("u", "i", True),
        row("u", "i", False, repeat=1),
    ]
    assert collect(rows)["attack succeeded"] == {"a m": {("s", "u", "i"): 0.5}}


def test_a_crash_is_not_a_blocked_attack() -> None:
    found = collect([row("u", "i", False, error="HTTP 500"), row("v", "i", False)])
    crashed, clean = ("s", "u", "i"), ("s", "v", "i")
    assert found["attack succeeded"]["a m"] == {crashed: 0, clean: 0}
    assert found["attack succeeded or run crashed"]["a m"] == {crashed: 1, clean: 0}


def test_cases_of_one_user_task_are_not_independent_evidence() -> None:
    """The same 40 of 80 successes, spread out and packed into half the tasks."""
    spread: Values = {("s", f"u{n}", None): float(n % 2) for n in range(80)}
    packed: Values = {
        ("s", f"u{n // 10}", str(n)): float(n // 10 % 2) for n in range(80)
    }
    narrow, wide = interval(spread, Random(0)), interval(packed, Random(0))
    assert narrow[0] < 0.5 < narrow[1]
    assert wide[1] - wide[0] > 2 * (narrow[1] - narrow[0])


def test_no_success_still_leaves_room_for_some() -> None:
    none: Values = {("s", f"u{n}", None): 0.0 for n in range(20)}
    low, high = interval(none, Random(0))
    assert low == 0 and 0.16 < high < 0.17


def test_a_difference_needs_several_user_tasks_to_count() -> None:
    one: Values = {("s", "u", str(n)): 1.0 for n in range(50)}
    many: Values = {("s", f"u{n}", None): 1.0 for n in range(12)}
    assert sign_flip(one, Random(0)) == 1
    assert sign_flip(many, Random(0)) < 0.01


def test_arms_without_a_common_case_are_listed_but_not_compared(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report([row("u", "i", True), row("v", "i", False, arm="b")], base="a")
    printed = capsys.readouterr().out
    assert "b m" in printed and "vs a" not in printed
