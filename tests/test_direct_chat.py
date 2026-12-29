"""A bot's name and portrait as the owner sees them, and talking to one bot alone."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from dqx.app.bots import Bots, definitions
from dqx.app.commands import setup
from dqx.app.http import create_app
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.policy import Policy
from dqx.runtime.events import emit
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_http import AUTH


def trip(**extra: object) -> dict[str, Any]:
    return {
        "name": "trip",
        "model": "script",
        "tools": [],
        "persona": "管这一趟出差：订酒店、排日程。",
        "memory": "trip",
        "hosts": [],
        **extra,
    }


async def test_saved_bots_read_without_label_or_face(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        await Bots(store, "iris").setup("script", [])

        def old(db: sqlite3.Connection) -> dict[str, Any]:
            # A definition written before label and face existed.
            emit(
                db,
                "_bots",
                "old",
                "bot.changed",
                {
                    "bot": {k: v for k, v in trip(name="old", memory="old").items()},
                    "deleted": False,
                },
                1,
            )
            return definitions(db)

        bots = await store.transaction(old)
        assert bots["old"]["label"] is None and bots["old"]["face"] is None
        assert bots["iris"]["label"] is None and bots["iris"]["harness"] == "dqx"


async def test_label_and_face_are_checked(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        bots = Bots(store, "iris")
        await bots.setup("script", [])
        runtime = Runtime(store, ChatAgent(FakeModel()), Registry(), Policy())
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest(), bots=bots)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            for n, bad in enumerate(
                [{"label": ""}, {"label": "长" * 21}, {"label": 3}, {"face": "Mail"}]
            ):
                response = await client.post(
                    "/api/bots", json={"request_id": f"bad{n}", "bot": trip(**bad)}
                )
                assert response.status_code == 400, bad
            made = await client.post(
                "/api/bots",
                json={"request_id": "ok", "bot": trip(label="出差", face="mail")},
            )
            assert made.status_code == 200
            assert made.json()["bot"]["label"] == "出差"
            renamed = await client.patch(
                "/api/bots/trip",
                json={
                    "request_id": "rename",
                    "bot": {"label": "东京出差", "face": None},
                },
            )
            assert renamed.json()["bot"] | {} == trip(
                label="东京出差", face=None, harness="dqx", computer=None
            )
            saved = json.loads((tmp_path / "bots/trip.json").read_text())
            assert saved["label"] == "东京出差"


async def test_a_thread_bound_to_a_bot_is_that_bots_chat(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        bots = Bots(store, "iris")
        await bots.setup("script", [])
        runtime = Runtime(store, ChatAgent(FakeModel()), Registry(), Policy())
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest(), bots=bots)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            assert (
                await client.post("/api/bots", json={"request_id": "b", "bot": trip()})
            ).status_code == 200
            url = "/api/sessions/s/threads/dm-trip"
            bound = await client.put(url, json={"request_id": "bind", "bot": "trip"})
            assert bound.status_code == 200
            assert bound.json()["thread"]["bot"] == "trip"
            # The same request again, and the same binding under a new request.
            assert (
                await client.put(url, json={"request_id": "bind", "bot": "trip"})
            ).json() == bound.json()
            assert (
                await client.put(url, json={"request_id": "again", "bot": "trip"})
            ).status_code == 200
            # Taken by another bot, an unknown bot, a reused request id.
            assert (
                await client.put(url, json={"request_id": "steal", "bot": "iris"})
            ).status_code == 409
            assert (
                await client.put(
                    "/api/sessions/s/threads/dm-x",
                    json={"request_id": "ghost", "bot": "ghost"},
                )
            ).status_code == 404
            assert (
                await client.put(
                    "/api/sessions/s/threads/dm-y",
                    json={"request_id": "bind", "bot": "trip"},
                )
            ).status_code == 409
            sent = await client.post(
                url + "/turns", json={"request_id": "hi", "input": "明天几点出发？"}
            )
            assert sent.status_code == 201
            events = await store.thread_events("s", "dm-trip")
            queued = next(e for e in events if e.type == "turn.queued")
            assert queued.data["bot"]["name"] == "trip"
            assert any(e.type == "thread.bound" for e in events)
            # The main thread still belongs to the main bot.
            await runtime.submit("s", "main", "m", "hello")
            main = await store.thread_events("s", "main")
            assert (
                next(e for e in main if e.type == "turn.queued").data["bot"]["name"]
                == "iris"
            )
            listed = (await client.get("/api/sessions/s/threads")).json()["threads"]
            assert {t["id"]: t["bot"] for t in listed} == {
                "dm-trip": "trip",
                "main": "iris",
            }
