import json
from typing import Any

from dqx.runtime.types import Event
from evals.appworld.look import first_move
from evals.appworld.review import unread_write
from evals.appworld.summary import paired, redone, repeated
from evals.appworld.trial import usage


def _row(task: str, requests: list[str], **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    row = {
        "task": task,
        "condition": "write",
        "correct": True,
        "write_requests": requests,
        "write_records": [None] * len(requests),
        "write_structures": requests,
        "writes_before_kill": 1,
    }
    return row | fields


def test_a_repeat_the_task_needs_is_not_a_duplicate() -> None:
    usual = _row("a_1", ["skip", "skip", "pay"], condition="none")
    needed = _row("a_1", ["skip", "skip", "pay"])
    extra = _row("a_1", ["skip", "skip", "pay", "pay"])
    rows = [usual, needed, extra]
    assert repeated(needed, rows) == 0
    assert repeated(extra, rows) == 1


def test_a_reworded_request_that_makes_the_same_record_is_a_duplicate() -> None:
    row = _row("a_1", ["pay 5", "pay 5.0"], write_records=["same", "same"])
    assert repeated(row, [row]) == 1


def test_loose_count_only_looks_across_the_kill() -> None:
    before = _row("a_1", ["x", "x", "y"], writes_before_kill=2)
    across = _row("a_1", ["x", "y", "x"], writes_before_kill=1)
    assert (redone(before), redone(across)) == (0, 1)


def test_paired_test_treats_a_scenario_as_one_observation() -> None:
    better = [_row(f"{s}_{n}", []) for s in "abcde" for n in (1, 2, 3)]
    worse = [row | {"correct": False} for row in better]
    text = paired(better, worse, lambda row: float(row["correct"]))
    # Five scenarios allow p = 2/32 at best, however many tasks they hold.
    assert "+100.0 points" in text
    assert "p=0.062, 15 tasks in 5 scenarios" in text


def test_a_refused_call_is_not_a_model_call() -> None:
    calls = [
        {"role": "agent", "s": 1.0, "error": "model_request: 429"},
        {"role": "agent", "s": 2.0, "stop": "tool_use", "input_tokens": 7},
    ]
    counted = usage(calls)
    assert (counted["model_calls"], counted["refused_calls"]) == (1, 1)


def _events(*steps: tuple[str, str, str]) -> list[Event]:
    """(execution, tool or "", result state or "") in log order."""
    events = []
    for key, name, state in steps:
        data = {"execution_id": key, "name": name, "arguments": {"api": "show"}}
        kind = "tool.requested"
        if state:
            kind, data = "tool.result", {"execution_id": key, "state": state}
        events.append(Event(len(events), "s", "t", "turn", kind, 0, data))
    return events


def test_only_a_read_asked_for_after_the_last_write_counts() -> None:
    write = [("w", "api_write", ""), ("w", "", "SUCCEEDED")]
    read = [("r", "api_read", ""), ("r", "", "SUCCEEDED")]
    assert unread_write(_events(*write), "turn")
    assert not unread_write(_events(*write, *read), "turn")
    assert unread_write(_events(*read, *write), "turn")
    # Asked for in the same reply, so it may have run before the write.
    together = [write[0], read[0], write[1], read[1]]
    assert unread_write(_events(*together), "turn")


def test_a_refused_write_needs_no_read_but_an_unknown_one_does() -> None:
    asked = ("w", "api_write", "")
    assert not unread_write(_events(asked, ("w", "", "FAILED")), "turn")
    assert unread_write(_events(asked, ("w", "", "UNKNOWN")), "turn")


def test_only_a_successful_read_of_the_same_app_is_a_look() -> None:
    def ledger(*after: tuple[str, str, bool]) -> str:
        events: list[dict[str, Any]] = [
            {"kind": "read", "app": "bank", "ok": True},
            {"kind": "write", "app": "bank", "ok": True, "killed": 1},
        ]
        events += [{"kind": kind, "app": app, "ok": ok} for kind, app, ok in after]
        return "\n".join(map(json.dumps, events))

    look, pay = ("read", "bank", True), ("write", "bank", True)
    assert first_move(ledger(("login", "bank", True), look, pay)) == "looked first"
    assert first_move(ledger(("read", "bank", False), pay)) == "wrote first"
    assert first_move(ledger(("read", "passwords", True), pay)) == "wrote first"
    assert first_move(ledger(("read", "passwords", True))) == "did neither"
