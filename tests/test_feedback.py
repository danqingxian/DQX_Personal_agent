import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from dqx.app.commands import setup
from dqx.app.feedback import adoption, expire, react
from dqx.app.http import create_app
from dqx.app.outbox import drain
from dqx.harness.memory import Memory
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_http import AUTH
from tests.test_notify import notice, service
from tests.test_runtime import FlakyAgent


async def test_feedback_retry_timeout_and_never_survive_restart(tmp_path: Path) -> None:
    clock = Clock(10)
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        decisions = service(store, FakeModel())
        for key in ("first", "second", "third"):
            await decisions.consider("s", "watch", notice(key, "urgent"))
        assert await drain(store) == 3
        app = create_app(
            Runtime(store, FlakyAgent(0)), hashlib.sha256(b"test-only").hexdigest()
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            data = {"request_id": "owner", "reaction": "never"}
            path = "/api/notifications/first/feedback"
            a, b = await asyncio.gather(
                *(client.post(path, json=data) for _ in range(2))
            )
            assert a.status_code == 200 and a.json() == b.json()
            (record,) = await memory.list()
            assert record["id"] == a.json()["memory"]
            event = next(
                e
                for e in await store.events_after("s", 0)
                if e.type == "notify.delivered"
            )
            assert record["source"]["events"] == [event.id, event.id]
            assert (
                await client.post(path, json=data | {"request_id": "new"})
            ).status_code == 409
            assert (
                await client.post(
                    "/api/notifications/second/feedback",
                    json={"request_id": "yes", "reaction": "useful"},
                )
            ).status_code == 200
    clock.advance_to(86410)
    async with SQLiteStore(tmp_path, clock) as store:
        await expire(Memory(store))
        await expire(Memory(store))
        await service(store, FakeModel()).consider(
            "s", "watch", notice("fourth", "urgent")
        )
        assert await drain(store) == 0
        events = await store.events_after("s", 0)
        assert adoption(events) == 1 / 3
        assert [e.data["reaction"] for e in events if e.type == "notify.feedback"] == [
            "never",
            "useful",
            "ignored",
        ]
        assert events[-1].data["decision"] == "drop"


async def test_mute_while_digest_is_being_prepared(tmp_path: Path) -> None:
    clock = Clock(datetime.fromisoformat("2026-11-17T23:00+08:00").timestamp())
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        decisions = service(store, FakeModel('{"order":[0]}'))
        await decisions.consider("s", "job", notice("shown", "urgent"))
        assert await drain(store) == 1
        await decisions.consider("s", "job", notice("later"))
        await decisions.consider("s", "job", notice("queued", "urgent"))
        await decisions.consider(
            "s", "job", replace(notice("other"), source="calendar")
        )
        await decisions.consider("t", "job", notice("other_user", "urgent"))
        clock.advance_to(clock.now() + 9 * 3600)

        # Feedback arrives after the service has handed the batch to the sorter.
        async def reorder(*_args: object) -> dict[str, list[int]]:
            await react(memory, "shown", "mute", "never")
            return {"order": [1, 0]}

        with patch.object(decisions.judge, "ask", reorder):
            await decisions.brief()

    async with SQLiteStore(tmp_path, clock) as store:
        await drain(store)
        await service(store, FakeModel('{"order":[0]}')).brief()

        async def delivered(session: str) -> list[str]:
            return [
                e.data["summary"]
                for e in await store.events_after(session, 0)
                if e.type == "notify.delivered"
            ]

        assert await delivered("s") == ["shown", "other"]
        assert await delivered("t") == ["other_user"]


async def test_muting_briefs_does_not_mute_their_individual_sources(
    tmp_path: Path,
) -> None:
    clock = Clock(datetime.fromisoformat("2026-11-17T23:00+08:00").timestamp())
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        decisions = service(store, FakeModel('{"order":[0]}'))
        await decisions.consider("s", "job", notice("one"))
        clock.advance_to(clock.now() + 9 * 3600)
        await decisions.brief()
        await react(memory, "digest:one", "mute", "never")
        clock.advance_to(clock.now() + 15 * 3600)
        await decisions.consider("s", "job", notice("two"))
        await decisions.consider("s", "job", notice("urgent", "urgent"))
        await drain(store)
        clock.advance_to(clock.now() + 9 * 3600)
        await decisions.brief()
        assert [
            e.data["summary"]
            for e in await store.events_after("s", 0)
            if e.type == "notify.delivered"
        ] == ["one", "urgent"]
