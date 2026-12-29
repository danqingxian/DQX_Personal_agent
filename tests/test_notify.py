from datetime import datetime
from pathlib import Path

from dqx.app.commands import setup
from dqx.app.notifications import Notifications
from dqx.app.outbox import drain
from dqx.app.quarantine import Quarantine
from dqx.harness.memory import Memory
from dqx.harness.notify import Candidate, NotifyContext, decide
from dqx.harness.skills import Skills
from dqx.harness.usage import Rates, Usage
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel


def service(store: SQLiteStore, model: FakeModel) -> Notifications:
    skills = Skills(Path("dqx/skills"))
    skills.load_index()
    return Notifications(store, Quarantine(model, Usage(store), Rates()), skills)


def notice(key: str, urgency: str = "normal") -> Candidate:
    return Candidate(key, None, "", key, urgency, "library")


def test_explicit_feedback_beats_urgency() -> None:
    assert decide(notice("a", "urgent"), NotifyContext(3, 9, ("never",))) == (
        "drop",
        "主人要求不再推送",
    )
    assert decide(notice("a", "urgent"), NotifyContext(3, 9)) == ("now", "需尽快处理")
    assert decide(notice("a"), NotifyContext(10, 5)) == ("digest", "达到每日上限")


async def test_quiet_hours_grouped_brief_and_daytime_delivery(tmp_path: Path) -> None:
    clock = Clock(datetime.fromisoformat("2026-11-17T23:00+08:00").timestamp())
    model = FakeModel('{"order":[1,0]}', '{"decision":"now","reason":"scheduled"}')
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        await Memory(store).setup()
        decisions = service(store, model)
        for key in ("one", "two"):
            await decisions.consider("s", "job", notice(key))
        assert not model.calls and await drain(store) == 0
        clock.advance_to(datetime.fromisoformat("2026-11-18T08:00+08:00").timestamp())
        await decisions.process()
        await decisions.process()
        await decisions.consider("s", "job", notice("three"))
        assert await drain(store) == 1
        events = await store.events_after("s", 0)
        assert [e.data["summary"] for e in events if e.type == "notify.delivered"] == [
            "two\none",
            "three",
        ]
        assert [e.data["decision"] for e in events if e.type == "notify.decided"] == [
            "digest",
            "digest",
            "now",
        ]
        assert len(model.calls) == 2
