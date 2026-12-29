"""Two independent local installations share a process, never an owner's context."""

import asyncio
import base64
import json
import sqlite3
from pathlib import Path

import pytest

from dqx.app import bots, delegation, items
from dqx.app.pages import kit, records, spaces, templates
from dqx.app.pages.compose import Data, InvalidPage
from dqx.harness.memory import Memory
from dqx.runtime.events import emit, select
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import RequestIdConflict
from evals.clock import Clock
from tests import pages


async def initialize(store: SQLiteStore) -> kit.Kits:
    return kit.Kits(await pages.initialize(store))


def pack() -> Data:
    return {
        "format": "dqx-kit-1",
        "title": "周末怎么走",
        "rule": "先核对换乘，再比较含税总价。",
        "roles": [
            {"name": "行程主笔", "task": "整合意见，把备选排成一页。"},
            {"name": "细节搭档", "task": "核对最晚到达时刻。"},
        ],
        "needs": ["calendar", "travel-journal"],
        "sections": ["table", "timeline"],
    }


async def _sender(directory: bots.Bots) -> tuple[Data, list[str]]:
    store = directory.store
    team = templates.Templates(directory)
    custom = await pages.member(
        directory, "private", "Private alias", "Private family preference"
    )
    built = await team.preview({"id": "personal-assistant"})
    nova = await team.install({"request_id": "nova", "preview": built["preview"]})
    imported = {
        "format": "nuphos-bot-bundle",
        "version": 1,
        "source": {
            "application": "nuphos-template",
            "templateId": "personal-assistant",
            "version": "1.2.0",
        },
        "bots": [
            {"key": "external", "name": "Nova", "instructions": "Private imported role"}
        ],
    }
    upload = base64.b64encode(json.dumps(imported).encode()).decode()
    external = await team.preview({"payload": upload})
    other = await team.install({"request_id": "upload", "preview": external["preview"]})
    lead = nova[0]["name"]
    await Memory(store, lead).add("pref", "preference", "Private household note")
    helpers = [custom, other[0]["name"]]

    def add(db: sqlite3.Connection) -> tuple[Data, list[str]]:
        app = spaces.create(db, "travel-journal", "Private diary", 100)
        state = {
            "goal": "Private goal",
            "edition": 2,
            "archived": False,
            "page": {
                "title": "Private title",
                "sections": [
                    {
                        "kind": "choice",
                        "id": "internal",
                        "title": "Private headings",
                        "rows": [{"text": "Private notes"}],
                    },
                    {
                        "kind": "draft",
                        "id": "other",
                        "title": "Private letter",
                        "rows": [],
                    },
                ],
            },
            "sources": [
                {
                    "type": "space",
                    "instance": app["id"],
                    "row": "Private row",
                    "text": "Private diary body",
                },
                {
                    "type": "file",
                    "name": "Private costs.xlsx",
                    "ref": "Private ref",
                    "text": "7300",
                },
                {
                    "type": "text",
                    "kind": "calendar",
                    "name": "Private agenda.ics",
                    "text": "Private event",
                },
                {
                    "type": "url",
                    "kind": "github",
                    "address": "https://example.org/Private",
                    "text": "Private address",
                },
            ],
            "team": {"lead": lead, "helpers": helpers},
            "method": {"rule": "Private rule"},
            "recipe": {"instructions": "Private instructions"},
            "routine": {
                "spec": {
                    "schedule": {"kind": "cron", "expression": "0 8 * * 1-5"},
                    "prompt": "Private wakeup instructions",
                },
                "enabled": True,
                "timeZone": "Asia/Singapore",
            },
            "aside": "Private surprise",
            "requests": ["Private request"],
        }
        item = items.insert(
            db, records.SESSION, "private-project", "dqx", "Private title", state, 100
        )
        emit(db, records.SESSION, item["thread"], "item.updated", item, 100)
        return {"project": item["id"], "revision": item["revision"]}, [
            lead,
            *helpers,
            app["id"],
            item["id"],
        ]

    return await store.transaction(add)


async def test_only_the_public_projection_crosses_from_the_owner_to_a_friend(
    tmp_path: Path,
) -> None:
    async with SQLiteStore(tmp_path / "sender", Clock(101)) as sender:
        author = await initialize(sender)
        project, identities = await _sender(author.directory)
        draft = await author.act("draft", project)
        with pytest.raises(items.Conflict):
            await author.act("draft", {**project, "revision": 4})
        public = draft["kit"]
        assert public["needs"] == ["travel-journal", "table", "calendar", "github"]
        assert public["sections"] == ["choice", "draft"]
        assert "routine" not in public
        assert public["roles"][0]["template"] == "personal-assistant@1.2.0"
        assert all("template" not in role for role in public["roles"][1:])
        for hidden in [
            "Private",
            "7300",
            "Asia/Singapore",
            "Nova",
            "example.org",
            *identities,
        ]:
            assert hidden not in json.dumps(draft, ensure_ascii=False)
        public.update(
            title="京都行程",
            rule="确认车站是否有电梯。",
            routine=draft["optionalRoutine"],
        )
        public["roles"][1].update(name="核对", task="找出车站的无障碍通道。")
        public["roles"][2].update(name="核算", task="分别比较往返价格。")
        checked = await author.act("preview", {"kit": public})
        assert "You are Nova" in checked["roles"][0]["instructions"]
        assert checked["roles"][0]["routines"][0]["enabled"] is False
        checked["kit"]["title"] = "Private mutation"
        dumped = await author.act("export", {"preview": checked["preview"]})
        assert dumped == public
        text = json.dumps(dumped, ensure_ascii=False, indent=2)
        for hidden in [
            "Private",
            "You are Nova",
            "7300",
            "Asia/Singapore",
            *identities,
        ]:
            assert hidden not in text
        assert await author.library() == []

    async with SQLiteStore(tmp_path / "friend", Clock(201)) as friend:
        receiver = await initialize(friend)
        before = await friend.transaction(bots.definitions, read=True)
        offer = await receiver.act("preview", {"payload": text})
        assert offer["installed"] is False
        assert await friend.transaction(bots.definitions, read=True) == before
        offer["roles"][0]["instructions"] = "Private mutation"
        result = await receiver.act(
            "install", {"preview": offer["preview"], "request_id": "confirm"}
        )
        assert result["recipe"]["instructions"] == public["rule"]
        assert result["recipe"]["sections"] == public["sections"]
        assert result["names"] == [r["name"] for r in public["roles"]]
        assert "routine" not in result["team"]
        assert (
            not result["routine"]["enabled"]
            and not result["routine"]["requestedEnabled"]
        )
        assert result["routine"]["schedule"] == draft["optionalRoutine"]
        assert await friend.open_turns() == []
        assert not await friend.transaction(spaces.instances, read=True)
        assert not await friend.transaction(records.listing, read=True)
        installed = await friend.transaction(bots.definitions, read=True)
        keys = [result["team"]["lead"], *result["team"]["helpers"]]
        assert len(installed) == len(before) + 3 and not set(keys) & set(identities)
        for i, key in enumerate(keys):
            member = installed[key]
            assert member["memory"] == key
            assert member["persona"] == bots.persona(
                result["names"][i],
                public["roles"][i]["task"],
                checked["roles"][i]["instructions"],
            )
            assert "Private" not in json.dumps(member)
        await Memory(friend, keys[0]).add("mine", "preference", "本机新偏好")
        again = await receiver.act(
            "preview", {"payload": json.dumps(dumped, sort_keys=True)}
        )
        assert again["installed"] is True
        assert result == await receiver.act(
            "install", {"preview": again["preview"], "request_id": "twice"}
        )
        assert await receiver.library() == [result]
        assert (await Memory(friend, keys[0]).list())[0]["text"] == "本机新偏好"

        prompts: list[str] = []

        class Fixture:
            def write(self, prompt: str) -> str:
                prompts.append(prompt)
                if len(prompts) <= 2:
                    return '{"answer":"请核对出发日期。"}'
                return json.dumps(
                    {
                        "title": "新计划",
                        "summary": "出发日待定。",
                        "sections": [
                            {
                                "kind": "note",
                                "title": "核对",
                                "id": "info",
                                "rows": [{"id": "answer", "text": "先看日历。"}],
                            }
                        ],
                    }
                )

        library = pages.library(receiver.directory, Fixture().write)
        runner = library.runtime
        receipt = await library.act(
            None,
            {
                "request_id": "my-task",
                "goal": "安排这周末的旅途。",
                "sources": [{"type": "text", "text": "接收者的周末安排"}],
                "team": result["team"],
                "recipe": result["recipe"],
            },
        )
        for _ in range(6):
            pending = await friend.open_turns()
            if not pending:
                break
            for turn in pending:
                await runner._execute(turn)
            await delegation.drain(friend)
        assert len(prompts) == 3
        assert all(
            public["rule"] in prompt and "Private" not in prompt for prompt in prompts
        )
        for prompt in prompts[:2]:
            task = json.loads(prompt.splitlines()[-1])["这次任务"]
            assert task["本次可读的资料"] == []
            assert task["主人最初想做的事"] == "安排这周末的旅途。"
        assert any("找出车站的无障碍通道" in prompt for prompt in prompts[:2])
        assert any("分别比较往返价格" in prompt for prompt in prompts[:2])
        assert "接收者的周末安排" in prompts[-1] and "本机新偏好" in prompts[-1]
        project = await friend.transaction(
            lambda db: records.get(db, receipt["id"]), read=True
        )
        assert project["state"]["page"]["title"] == "新计划"
        assert not project["state"]["watch"] and "routine" not in project["state"]

        # Only a separate, explicit selection in the new owner's zone activates it.
        await library.act(
            receipt["id"],
            {
                "action": "cadence",
                "request_id": "schedule",
                "revision": project["revision"],
                "days": [1, 2, 3, 4, 5],
                "time": "08:00",
                "timeZone": "UTC",
                "prompt": "请核对出发日",
            },
        )
        saved = await friend.transaction(
            lambda db: records.get(db, receipt["id"]), read=True
        )
        routine = saved["state"]["routine"]
        assert routine["due"] == 8 * 3600
        assert "Private" not in routine["spec"]["prompt"]


async def test_preview_expiry_retries_and_concurrent_installation(
    tmp_path: Path,
) -> None:
    clock = Clock(0)
    async with SQLiteStore(tmp_path, clock) as store:
        kits = await initialize(store)
        first = await kits.act("preview", {"kit": pack()})
        request = {"request_id": "a", "preview": first["preview"]}
        with pytest.raises(InvalidPage):
            await kits.act("install", {**request, "kit": pack()})
        missing = await kits.act("preview", {"kit": {**pack(), "title": "另一份"}})
        one, two = await asyncio.gather(
            kits.act("install", request),
            kits.act("install", {**request, "request_id": "b"}),
        )
        assert one == two
        assert await kits.library() == [one]
        with pytest.raises(RequestIdConflict):
            await kits.act(
                "install", {"request_id": "a", "preview": missing["preview"]}
            )
        clock.advance_to(900)
        for action, body in (
            ("export", {"preview": missing["preview"]}),
            ("install", {"request_id": "c", "preview": missing["preview"]}),
        ):
            with pytest.raises(InvalidPage, match="失效"):
                await kits.act(action, body)
    async with SQLiteStore(tmp_path, clock) as store:
        kits = await initialize(store)
        assert await kits.library() == [one]
        assert await kits.act("install", request) == one
        with pytest.raises(InvalidPage, match="失效"):
            await kits.act("install", {**request, "request_id": "new"})
        reviewed = await kits.act("preview", {"kit": pack()})
        assert reviewed["installed"]
        assert (
            await kits.act(
                "install", {"request_id": "again", "preview": reviewed["preview"]}
            )
            == one
        )
        count = await store.transaction(
            lambda db: len(list(select(db, "kit.installed", session="_kits"))),
            read=True,
        )
        assert count == 1


async def test_unknown_or_private_content_never_gets_an_offer(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(0)) as store:
        kits = await initialize(store)
        for changed in (
            {"format": "dqx-method-1"},
            {"sources": [{"name": "bill"}]},
            {"history": []},
            {"id": "ignored"},
            {"preferences": "refuse"},
            {"active": False},
            {"autoStart": True},
            {"watch": True},
            {"roles": []},
            {"roles": [pack()["roles"][0]] * 2},
            {"roles": [{"name": "a", "task": "b", "memory": "private"}]},
            {
                "roles": [
                    {"name": "a", "task": "b", "template": "personal-assistant@0.0.0"}
                ]
            },
            {"roles": [{"name": "a", "task": "b", "instructions": "extra"}]},
            {"sections": ["table", "table"]},
            {"needs": ["github", "linked-account"]},
            {"needs": [{"kind": "mail"}]},
            {"routine": {"kind": "cron", "expression": "0 8 * * *", "enabled": True}},
            {"routine": {"kind": "cron", "expression": "0 8 * * *", "prompt": "extra"}},
            {"routine": {"kind": "event", "event": "gmail.new_message"}},
            {"routine": {"kind": "interval", "seconds": 60}},
            {"routine": {"kind": "cron", "expression": "0 8 31 2 *"}},
            {"title": "a\u202eb"},
            {"title": "a" * 61},
            {"rule": "x" * 601},
            {"rule": "token=" + "trial" * 6 + "1"},
            {"rule": "https://example.org/page"},
            {"rule": "../files/notes.txt"},
            {"rule": "member-" + "a" * 12},
            {"rule": r"C:\Users\private\notes"},
            {"rule": "friend" + "@" + "example.org"},
        ):
            with pytest.raises(InvalidPage):
                await kits.act("preview", {"kit": {**pack(), **changed}})
        for raw in (
            '{"format":"ignored","format":"dqx-kit-1"}',
            " " * 32769,
            json.dumps([pack()]),
        ):
            with pytest.raises(InvalidPage):
                await kits.act("preview", {"payload": raw})
        assert not await kits.library()
        assert set(await store.transaction(bots.definitions, read=True)) == {"dqx"}
