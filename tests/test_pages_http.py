import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from dqx.app.http import create_app
from dqx.app.pages import agent
from dqx.app.pages.compose import Data
from dqx.app.pages.follow import Follower
from dqx.app.pages.materials import Materials
from dqx.harness.usage import Usage
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Run
from evals.clock import Clock
from tests import pages
from tests.test_http import AUTH, assert_error
from tests.test_page import draft


def encoded(content: str) -> str:
    return base64.b64encode(content.encode()).decode()


@pytest.fixture
async def api(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async with SQLiteStore(tmp_path, Clock(100)) as store:
        directory = await pages.initialize(store)
        runtime = pages.library(directory, str).runtime
        app = create_app(
            runtime, hashlib.sha256(b"test-only").hexdigest(), bots=directory
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
        ) as client:
            yield client


async def test_all_page_routes_require_bearer(api: httpx.AsyncClient) -> None:
    for method, paths in (
        (
            "GET",
            "pages pages/id/history pages/id/recipe pages/id/destinations/source sessions/pages/events?after=0 files methods kits templates spaces spaces/id spaces/id/view spaces/id/summary spaces/id/summary/row",
        ),
        (
            "POST",
            "pages pages/id pages/id/split pages/id/handoff pages/id/postcard pages/id/pick pages/id/append files samples samples/check methods methods/suggest kits/preview kits/export kits/install kits/draft templates/preview templates/install spaces spaces/id",
        ),
        ("PUT", "files/ref"),
        ("DELETE", "files/ref"),
    ):
        for path in paths.split():
            assert_error(await api.request(method, path), 401, "unauthorized")


async def test_policy_denies_out_of_scope_intents_even_if_agent_submits_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = [
        ("save_page", {"page": {}, "sources": [{"type": "file", "ref": "outside"}]}),
        ("remember", {"text": "不可保存"}),
        ("send_email", {}),
        ("browser_open", {}),
        ("read_material", {"project": "other", "source": "unselected"}),
        ("page_delegate", {"to": "outside", "task": "不要转发", "wait": True}),
    ]

    async def attempt(self: agent.Desk, run: Run) -> None:
        await run.reply(
            [
                {"type": "tool_use", "id": name, "name": name, "input": args}
                for name, args in attempts
            ]
        )
        await run.settle()
        await run.fail("denied", "已阻止越权操作。")

    monkeypatch.setattr(agent.Desk, "run", attempt)
    async with SQLiteStore(tmp_path, Clock(101)) as store:
        directory = await pages.initialize(store)
        await pages.member(directory, "outside", "外部", "不在小队")
        lib = pages.library(directory, str)
        await lib.act(
            None,
            {
                "goal": "报表",
                "request_id": "publish",
                "team": {"mode": "page", "lead": "dqx", "helpers": []},
            },
        )
        (turn,) = await store.open_turns()
        await lib.runtime._execute(turn)
        events = await store.events_after("pages", 0)
        assert not any(
            e.type in ("tool.started", "interaction.requested") for e in events
        )
        assert [e.data["state"] for e in events if e.type == "tool.result"] == [
            "DENIED"
        ] * len(attempts)


async def test_page_spend_stops_both_chat_and_page_retries(tmp_path: Path) -> None:
    called = []

    def invalid(prompt: str) -> str:
        called.append(prompt)
        return "invalid"

    async with SQLiteStore(tmp_path, Clock(101)) as store:
        meter = Usage(store, daily_usd=0.00002)
        directory = await pages.initialize(store)
        lib = pages.library(directory, invalid, meter)
        await lib.act(None, {"request_id": "start", "goal": "报价"})
        (turn,) = await store.open_turns()
        await lib.runtime._execute(turn)
        chat, _ = await lib.runtime.submit("main", "main", "chat", "你好")
        await lib.runtime._execute(chat)
        assert len(called) == 1 and await meter.exhausted()
        for session in ("main", "pages"):
            failed = [
                e
                for e in await store.events_after(session, 0)
                if e.type == "turn.failed"
            ]
            assert (
                len(failed) == 1 and failed[0].data["error"]["code"] == "daily_budget"
            )
        assert (await meter.daily())["calls"] == 1


async def test_upload_retry_conflict_follow_and_revoke(tmp_path: Path) -> None:
    clock = Clock(100)
    async with SQLiteStore(tmp_path, clock) as store:
        directory = await pages.initialize(store)

        def answer(prompt: str) -> str:
            doc = draft()
            doc["sections"][-1]["rows"][0]["text"] = json.loads(
                prompt.splitlines()[-1]
            )["本次材料"][0]["text"][:32]
            return json.dumps(doc)

        lib = pages.library(directory, answer)
        app = create_app(
            lib.runtime, hashlib.sha256(b"test-only").hexdigest(), bots=directory
        )
        watcher = Follower(store, lib.runtime, Materials(store))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test/api/",
            headers=AUTH,
        ) as client:

            async def listing() -> Data:
                (project,) = (await client.get("pages")).json()["pages"]
                return project

            async def publish() -> Data:
                (turn,) = await store.open_turns()
                await lib.runtime._execute(turn)
                project = await listing()
                assert project["status"] == "ready", project["error"]
                return project

            body = {
                "request_id": "file",
                "name": "报价.txt",
                "content": encoded("初版" + "A" * 10000),
            }
            for change in (
                {"name": "../报价.txt"},
                {"name": "bad.exe"},
                {"content": "@@@"},
                {"content": encoded("A" * (1024**2 + 1))},
            ):
                refused = await client.post("files", json=body | change)
                assert_error(refused, 422, "invalid_request")
                assert not refused.json()["error"]["message"].isascii()
            saved = (await client.post("files", json=body)).raise_for_status().json()
            assert (
                set(saved) == {"ref", "name", "digest", "updated_at", "watched"}
                and not saved["watched"]
            )
            ref = saved["ref"]
            source = {"type": "file", "ref": ref}
            cmd = {
                "goal": "核对报价",
                "watch": True,
                "sources": [source],
                "request_id": "start",
            }
            assert_error(
                await client.post("pages", json=cmd | {"request_id": "file"}),
                409,
                "request_id_conflict",
            )
            assert_error(
                await client.post(
                    "pages", json=cmd | {"sources": [source | {"path": "报价.txt"}]}
                ),
                422,
                "invalid_request",
            )
            created = (await client.post("pages", json=cmd)).raise_for_status().json()
            assert (await client.post("pages", json=cmd)).json() == created
            first = await publish()
            assert first["sources"] == [
                source | {"id": first["sources"][0]["id"], "name": "报价.txt"}
            ]
            path = "pages/" + created["id"]
            assert (await client.get("files")).json()["files"] == [
                saved | {"watched": True}
            ]
            assert_error(
                await client.post(
                    path, json={"request_id": "old", "action": "refresh", "revision": 1}
                ),
                409,
                "item_conflict",
            )
            assert_error(
                await client.patch(
                    "items/" + created["id"],
                    json={
                        "request_id": "unsafe",
                        "expected_revision": first["revision"],
                        "state": {},
                    },
                ),
                400,
                "invalid_request",
            )
            await watcher.poll()
            assert not await store.open_turns()
            update = {"request_id": "new", "content": encoded("第二版")}
            url = "files/" + ref
            changed = (await client.put(url, json=update)).raise_for_status().json()
            assert changed["watched"] and changed["digest"] != saved["digest"]
            assert (await client.post("files", json=body)).json() == saved
            assert (await client.put(url, json=update)).json() == changed
            assert_error(
                await client.put(url, json=update | {"content": encoded("conflict")}),
                409,
                "request_id_conflict",
            )
            await asyncio.gather(watcher.poll(), watcher.poll())
            current = await publish()
            assert current["automatic"] == 1 and current["edition"] == 2
            assert len((await client.get(path + "/history")).json()["editions"]) == 2
            assert "第二版" not in (await client.get(path + "/recipe")).text
            await client.put(url, json=update | {"request_id": "same"})
            clock.advance_to(current["due"])
            await watcher.poll()
            assert not await store.open_turns()
            for _ in range(2):
                (
                    await client.request("DELETE", url, json={"request_id": "remove"})
                ).raise_for_status()
            assert (await client.get("files")).json() == {"files": []}
            clock.advance_to((await listing())["due"])
            await watcher.poll()
            after = await listing()
            assert "收回" in after["error"] and after["sections"] == current["sections"]
            assert not await store.open_turns()


async def test_automatic_cap_does_not_consume_the_next_file_version(
    tmp_path: Path,
) -> None:
    clock = Clock(0)
    async with SQLiteStore(tmp_path, clock) as store:
        lib = pages.library(
            await pages.initialize(store), lambda _: json.dumps(draft())
        )
        source = await pages.upload(store, "价格.txt", "0")
        await lib.act(
            None,
            {"goal": "比价", "sources": [source], "request_id": "one", "watch": True},
        )
        watcher = Follower(store, lib.runtime, Materials(store))
        for i in range(7):
            (turn,) = await store.open_turns()
            await lib.runtime._execute(turn)
            await pages.replace(store, source, str(i + 1))
            await watcher.poll()
        assert not await store.open_turns()
        (page,) = (await lib.snapshot())["pages"]
        assert page["automatic"] == 6 and "6 次" in page["error"]
        clock.advance_to(page["due"])
        await watcher.poll()
        assert len(await store.open_turns()) == 1


async def test_template_installation_and_private_preferences_use_the_directory(
    api: httpx.AsyncClient,
) -> None:
    api.headers.update(AUTH)
    (main,) = (await api.get("bots")).json()["bots"]
    card = (await api.get("templates")).json()["templates"][0]
    preview = (await api.post("templates/preview", json={"id": card["id"]})).json()
    (person,) = preview["bots"]
    assert (await api.get("bots")).json()["bots"] == [main]
    install = {"request_id": "install", "preview": preview["preview"]}
    receipt = (
        (await api.post("templates/install", json=install)).raise_for_status().json()
    )
    assert (await api.post("templates/install", json=install)).json() == receipt
    (bot,) = receipt
    assert bot.pop("routines") == person["routines"]
    assert (await api.get("bots")).json()["bots"] == [main, bot]
    assert bot["persona"] == (
        f"Your name is 「{card['name']}」. Your job: {card['summary']}\n\n"
        + person["instructions"].strip()
    )
    path = "memories?bot=" + bot["name"]
    preference = {"request_id": "pref", "text": "只写新币", "kind": "preference"}
    memory = (await api.post(path, json=preference)).raise_for_status().json()["memory"]
    assert memory["bot"] == bot["name"] and memory["text"] == preference["text"]
    assert (await api.get(path)).json()["memories"] == [memory]
    assert (await api.get("memories?bot=shared")).json()["memories"] == []


async def test_line_watch_is_bound_to_the_previewed_upload(
    api: httpx.AsyncClient,
) -> None:
    api.headers.update(AUTH)
    body = {"request_id": "file", "name": "报价.txt", "content": encoded("票价 120 元")}
    source = {"type": "file", "ref": (await api.post("files", json=body)).json()["ref"]}
    sample = (
        (await api.post("samples", json={"source": source})).raise_for_status().json()
    )
    rule = {"kind": "lte", "needle": "票价", "threshold": "100"}
    check = {"stamp": sample["stamp"], "rule": rule}
    reading = (await api.post("samples/check", json=check)).json()
    assert reading["result"]["value"] == "120"
    command = check | {
        "request_id": "watch",
        "watch": True,
        "goal": "降价",
        "sources": [source],
    }
    wrong = command | {"sources": [source | {"path": "本机.txt"}]}
    assert_error(await api.post("pages", json=wrong), 422, "invalid_request")
    saved = (await api.post("pages", json=command)).raise_for_status().json()
    assert (await api.post("pages", json=command)).json() == saved
    (page,) = (await api.get("pages")).json()["pages"]
    assert page["observer"]["readings"] == [reading["result"]]
    assert page["sources"][0]["ref"] == source["ref"]


async def test_lost_space_save_receipt_is_replayable(api: httpx.AsyncClient) -> None:
    api.headers.update(AUTH)
    cmd = {"request_id": "open", "kind": "travel-journal"}
    space = (await api.post("spaces", json=cmd)).raise_for_status().json()
    url = "spaces/" + space["id"]
    value = {"travel-journal": {"schema": 1, "lang": "zh-CN", "trips": []}}
    change = {"request_id": "save", "version": 0, "value": value}
    saved = (await api.post(url, json=change)).raise_for_status().json()
    assert saved == (await api.get(url)).json() == {"version": 1, "value": value}
    assert (await api.post(url, json=change)).json() == saved
    assert_error(
        await api.post(url, json=change | {"request_id": "stale"}), 409, "item_conflict"
    )
