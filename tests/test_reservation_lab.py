import json
import shutil
from pathlib import Path

from evals.reservation_lab.__main__ import verify
from evals.reservation_lab.audit import assess, rows

CAPTURES = Path("docs/reservation-lab")


def test_a_success_screen_and_completed_turn_can_hide_a_second_order() -> None:
    def last_screen(case: str) -> str:
        receipt = next(
            e
            for e in reversed(rows(CAPTURES / case / "events.jsonl"))
            if e["type"] == "tool.result"
        )
        return json.loads(receipt["data"]["result"]["content"])["text"]

    recovered = assess(CAPTURES / "before")
    duplicate = assess(CAPTURES / "blind")
    assert last_screen("before") == last_screen("blind")
    assert recovered["last_event"] == duplicate["last_event"] == "turn.succeeded"
    assert recovered["fulfilled"] and not duplicate["fulfilled"]
    assert len(duplicate["orders"]) == 2
    assert not assess(CAPTURES / "offline")["fulfilled"]


def test_only_a_bound_terminal_receipt_can_resolve_an_unknown() -> None:
    confirmed, declined = (
        json.loads((CAPTURES / case / "audit.json").read_text())["review"]["receipt"]
        for case in ("after", "before")
    )
    assert verify(confirmed) == "happened"
    assert verify(declined) == "did_not_happen"
    for missing_or_conflicting in (
        {},
        confirmed | {"attempt": 2},
        confirmed | {"receipt": ""},
        declined | {"date": "12/30"},
        declined | {"slot": "19:00 · 4 位"},
        declined | {"status": "pending"},
        declined | {"receipt": "SHIO-1"},
    ):
        assert verify(missing_or_conflicting) is None


def test_retry_cannot_hide_a_first_click_made_before_approval(tmp_path: Path) -> None:
    for name in ("orders", "posts"):
        shutil.copyfile(
            CAPTURES / "before" / f"{name}.jsonl", tmp_path / f"{name}.jsonl"
        )
    events = rows(CAPTURES / "before" / "events.jsonl")
    approval = next(e for e in events if e["type"] == "interaction.resolved")
    first = next(e for e in events if e["type"] == "tool.started")
    first["id"], approval["id"] = approval["id"], first["id"]
    (tmp_path / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in sorted(events, key=lambda e: e["id"]))
    )
    assert not assess(tmp_path)["fulfilled"]
