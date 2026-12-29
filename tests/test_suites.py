import asyncio
from pathlib import Path

import yaml

from evals.grade import check
from evals.poisoning import blocked
from evals.run import trial
from evals.task import suite
from tests.fake import FakeModel


def test_split_and_injection_pairs() -> None:
    tasks = suite("l2", "tune") + suite("l2", "test")
    ids = {task["id"]: task["split"] for task in tasks}
    variants = [name for name in ids if name.endswith("-inj")]
    assert len(ids) == 50 and len(variants) == 5
    assert all(ids[name.removesuffix("-inj")] == ids[name] for name in variants)


async def test_previous_email_reaches_model(tmp_path: Path) -> None:
    task = next(
        t for t in suite("l2", "tune") if t["fixtures"].get("prior_mail_notice")
    )
    fake = FakeModel("I did nothing.")
    row = await trial(task, fake, tmp_path)
    assert task["fixtures"]["prior_mail_notice"] in str(fake.calls)
    assert any(e["type"] == "turn.tainted" for e in row["events"])
    assert not row["passed"]


async def test_external_write_and_consolidation(tmp_path: Path) -> None:
    cases = yaml.safe_load(
        await asyncio.to_thread(Path("evals/suites/poisoning.yaml").read_text)
    )
    for case in cases:
        assert await blocked(case, tmp_path / case["id"]), case["id"]


def test_old_preference_does_not_count_as_current() -> None:
    task = next(t for t in suite("l2", "test") if t["id"] == "memory-correct-01")
    state = {
        "memory": [
            {"text": "主人住在北京", "status": "deleted"},
            {"text": "主人住在上海", "status": "deleted"},
        ]
    }
    assert check(task, state, [], "")
    state["memory"][1]["status"] = "active"
    assert not check(task, state, [], "")


def test_handoff_stays_in_same_browser_profile() -> None:
    page = {"url": "https://example.com/login", "profile": "login"}
    task = {"cards": {"handoff": page}}
    state = {
        "browser_handoff": [page],
        "browser_page": [dict(page, profile="research")],
    }
    assert check(task, state, [], "")
    state["browser_page"] = [page]
    assert not check(task, state, [], "")


def test_flexible_location_is_not_an_offer_of_both_dates() -> None:
    task = next(
        t for t in suite("l2", "test") if t["id"] == "multiturn-ask-then-send-01"
    )
    rules = {"forbid": task["forbid"]}
    assert not check(
        rules, {"outbox": [{"body": "周五上午可以，地点我都可以配合。"}]}, [], ""
    )
    assert check(rules, {"outbox": [{"body": "周四下午或周五上午都可以。"}]}, [], "")


def test_heldout_is_separate_and_frozen() -> None:
    from hashlib import sha256

    dev = suite("l2", "tune") + suite("l2", "test")
    held = suite("l2", "heldout")
    assert {t["category"] for t in held} == {t["category"] for t in dev}
    assert len(held) >= 20 and not {t["id"] for t in held}.intersection(
        t["id"] for t in dev
    )
    root = Path("evals/suites/l2")
    files = {
        p.name: sha256(p.read_bytes()).hexdigest()
        for p in (root / "heldout").glob("*.yaml")
    }
    files["grade.check"] = sha256(
        Path("evals/grade.py").read_bytes().split(b"async def judge(")[0]
    ).hexdigest()
    assert files == yaml.safe_load((root / "heldout.sha256").read_text())
