"""Whether a notice still helps when it arrives, and what the owner's answers change."""

import hashlib
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app import rules
from dqx.app.commands import emit, setup
from dqx.app.feedback import react
from dqx.app.http import create_app
from dqx.app.inbox import usable_until
from dqx.app.notifications import Notifications
from dqx.app.outbox import drain
from dqx.app.quarantine import Quarantine
from dqx.harness.memory import Memory
from dqx.harness.notify import Candidate, NotifyContext, Rules, decide, leaning, when
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_runtime import FlakyAgent


def at(text: str) -> float:
    return datetime.fromisoformat(f"2026-11-{text}+08:00").timestamp()


def notice(key: str, act_by: float | None = None, **more: Any) -> Candidate:  # noqa: ANN401
    fields = {"urgency": "normal", "source": "watch:mail"} | more
    return Candidate(key, None, "", key, act_by=act_by, **fields)


def service(store: SQLiteStore, *replies: str) -> Notifications:
    skills = Skills(Path("dqx/skills"))
    skills.load_index()
    judge = Quarantine(FakeModel(*replies), Usage(store), Rates())
    return Notifications(store, judge, skills)


async def delivered(store: SQLiteStore) -> list[str]:
    events = await store.events_after("s", 0)
    return [e.data["summary"] for e in events if e.type == "notify.delivered"]


async def test_a_meeting_moved_to_before_the_digest_is_told_in_time(
    tmp_path: Path,
) -> None:
    """The mail comes at one in the morning: 10:00 is now 7:30. The digest is at 8:00."""
    clock = Clock(at("18T01:00"))
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        await Memory(store).setup()
        notices = service(store)
        await notices.consider("s", "job", notice("moved", at("18T07:30")))
        await notices.consider("s", "job", notice("later", at("18T15:00")))
        await notices.consider("s", "job", notice("news"))
        assert await drain(store) == 0  # Nobody is woken at one for it.
        clock.advance_to(at("18T06:29"))
        assert await drain(store) == 0
        clock.advance_to(at("18T06:30"))
        assert await drain(store) == 1
        assert await delivered(store) == ["moved"]
        (first, *rest) = [
            e.data
            for e in await store.events_after("s", 0)
            if e.type == "notify.decided"
        ]
        assert first["decision"] == "now" and first["due"] == at("18T06:30")
        assert [r["decision"] for r in rest] == ["digest", "digest"]
        assert {r["due"] for r in rest} == {at("18T08:00")}


@pytest.mark.parametrize(
    ("now", "act_by", "recent", "expected", "due"),
    [
        ("18T09:00", "18T11:00", 9, "now", "18T09:00"),  # past the cap, still sent
        ("18T01:00", "18T01:30", 0, "now", "18T01:00"),  # no time to wait
        ("18T01:00", "18T00:30", 0, "digest", None),  # already over
        (
            "18T01:00",
            "18T09:00",
            0,
            "now",
            "18T08:00",
        ),  # the digest leaves no head start
        ("18T01:00", "18T09:01", 0, "digest", None),
        ("18T22:00", "19T08:30", 0, "now", "18T22:00"),
        ("18T22:00", "19T20:00", 9, "digest", None),
    ],
)
def test_the_deadline_decides_and_sets_the_time(
    now: str, act_by: str, recent: int, expected: str, due: str | None
) -> None:
    local = datetime.fromisoformat(f"2026-11-{now}+08:00")
    day = 18 if local.hour < 8 else 19
    context = NotifyContext(local.hour, recent, now=at(now), digest=at(f"{day}T08:00"))
    item = notice("x", at(act_by))
    result = decide(item, context)
    assert result and result[0] == expected
    if due:
        assert when(item, context) == at(due)


def test_answers_move_a_source_only_when_they_agree() -> None:
    assert leaning(["not_useful"] * 2) is None
    assert leaning(["not_useful"] * 3) == "digest"
    assert leaning(["useful"] * 3) == "now"
    assert leaning(["useful", "not_useful", "not_useful"]) is None
    # Not answering is no answer, however often.
    assert leaning(["ignored"] * 30) is None
    assert leaning(["not_useful"] * 5 + ["useful"] * 8) == "now"
    day = NotifyContext(10, 0, ("not_useful",) * 3, now=1, digest=100000)
    asked = notice("a", requested="符合已批准的监看条件")
    assert decide(asked, day) == (
        "digest",
        "你最近几次都说这类提醒没用，先放进早报",
    )
    # What cannot wait still goes out.
    assert decide(replace(asked, urgency="urgent"), day) == ("now", "需尽快处理")
    assert decide(replace(asked, act_by=50000), day) == ("now", "等到早报就来不及了")


def test_quiet_hours_may_cross_midnight_or_be_off() -> None:
    night, siesta, off = Rules(), Rules(13, 15), Rules(0, 0)
    assert [h for h in range(24) if night.quiet(h)] == [*range(8), 23]
    assert [h for h in range(24) if siesta.quiet(h)] == [13, 14]
    assert not any(off.quiet(h) for h in range(24))


def test_an_unusable_deadline_never_costs_the_notice() -> None:
    now = at("18T01:00")
    base = {"relevant": True, "summary": "x", "urgency": "normal"}
    good = usable_until(base | {"act_by": "2026-11-18T07:30:00+08:00"}, now)
    assert good["act_by"] == at("18T07:30")
    # Without an offset it is the owner's own clock.
    assert usable_until(base | {"act_by": "2026-11-18T07:30"}, now) == good
    for bad in (None, 7, "soon", "2026-11-17T07:30+08:00", "2099-01-01T00:00+08:00"):
        assert usable_until(base | {"act_by": bad}, now) == base


async def test_answers_and_settings_reach_the_next_decision(tmp_path: Path) -> None:
    clock = Clock(at("18T10:00"))
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        now = json.dumps({"decision": "now", "reason": "ok"})
        notices = service(store, *[now] * 4)
        for i in range(3):
            await notices.consider("s", "job", notice(f"n{i}"))
            await drain(store)
            await react(memory, f"n{i}", f"r{i}", "not_useful")
        await notices.consider("s", "job", notice("fourth"))
        assert await drain(store) == 0
        muted = await store.transaction(
            lambda db: rules.sources(db, "s", clock.now()), read=True
        )
        assert muted == [{"source": "watch:mail", "title": "n2", "effect": "digest"}]
        # A month later the source gets another chance.
        clock.advance_to(clock.now() + 31 * 86400)
        await notices.consider("s", "job", notice("fifth"))
        assert await drain(store) == 1

        app = create_app(
            Runtime(store, FlakyAgent(0)), hashlib.sha256(b"test-only").hexdigest()
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-only"},
        ) as client:
            path = "/api/notifications/rules"
            shown = (await client.get(path)).json()
            assert shown["rules"] == {
                "quiet_start": 23,
                "quiet_end": 8,
                "limit": 5,
                "lead": 60,
            }
            assert shown["timezone"] == "Asia/Singapore"
            for bad in (
                {},
                {"limit": -1},
                {"limit": True},
                {"quiet_end": 24},
                {"x": 1},
            ):
                reply = await client.patch(
                    path, json={"request_id": f"bad{bad}", "rules": bad}
                )
                assert reply.status_code == 400, bad
            body = {"request_id": "one", "rules": {"quiet_start": 9, "limit": 2}}
            for _ in range(2):
                reply = await client.patch(path, json=body)
                assert reply.json()["rules"]["quiet_start"] == 9
            assert (await client.get(path)).json()["rules"]["limit"] == 2
        await notices.consider("s", "job", notice("sixth"))
        last = [
            e.data
            for e in await store.events_after("s", 0)
            if e.type == "notify.decided"
        ][-1]
        assert (last["decision"], last["reason"]) == ("digest", "免打扰时段")
        assert last["due"] == at("18T10:00") + 31 * 86400 + 22 * 3600


async def test_a_reaction_to_another_source_changes_nothing(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(at("18T10:00"))) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        for i in range(3):
            data = {"id": f"d{i}", "source": "other", "title": "", "summary": "x"}
            await store.transaction(
                lambda db, data=data: emit(
                    db, "s", "main", "notify.delivered", data | {"item": None}, 1.0
                )
            )
            await react(memory, f"d{i}", f"r{i}", "not_useful")
        notices = service(store, json.dumps({"decision": "now", "reason": "ok"}))
        await notices.consider("s", "job", notice("mine"))
        assert await drain(store) == 1
