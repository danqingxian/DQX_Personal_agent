import asyncio
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from dqx.app.bots import DEFAULTS, Bots, definitions
from dqx.app.commands import setup
from dqx.app.http import create_app
from dqx.app.items import Items
from dqx.app.main import Team
from dqx.app.timers import Timers, fire_due
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.runtime.events import emit
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_http import AUTH


def profile(name: str, tools: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "model": "script",
        "tools": tools or [],
        "persona": "writer",
        "memory": name,
        "hosts": [],
    }


async def test_protected_scopes_and_definition_at_acceptance(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        bots = Bots(store, "iris")
        await bots.setup("script", ["remember", "recall"])
        private = Memory(store, "iris", share=True)
        await private.setup()
        versions = []

        def build(queued: dict[str, Any]) -> tuple[ChatAgent, Registry]:
            versions.append(queued["bot"]["persona"])
            return ChatAgent(FakeModel("ok"), memory=private), Registry(
                MemoryTools(private)
            )

        team = Team(store, build)
        runtime = Runtime(store, team, team, Policy())
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest(), bots=bots)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            first, _ = await runtime.submit("s", "main", "one", "orchard")
            change = {"request_id": "edit", "bot": {"persona": "new", "tools": []}}
            for _ in range(2):
                assert (
                    await client.patch("/api/bots/iris", json=change)
                ).status_code == 200
            second, _ = await runtime.submit("s", "main", "two", "orchard")
            for key in (first.id, second.id):
                turn = await store.start_run(key)
                assert turn
                events = await store.thread_events("s", "main")
                gate = Policy()
                assert gate.decide(
                    ToolCall("a", key, "x", "recall", {}, Replay.SAFE), turn, events
                ) == ("allow" if key == first.id else "deny")
                await team.run(Run(runtime, turn, events))
            assert versions[0] != "new" and versions[1] == "new"
            assert (
                await client.post(
                    "/api/bots", json={"request_id": "new", "bot": profile("rose")}
                )
            ).status_code == 200
            assert (tmp_path / "bots/rose.json").is_file()
            assert (
                await client.post(
                    "/api/memories",
                    json={"request_id": "mem", "kind": "fact", "text": "orchard trees"},
                )
            ).status_code == 200
            other = Memory(store, "rose")
            assert len(await other.recall("orchard")) == 1
            assert not await other.list()
            assert (
                await MemoryTools(other).start(
                    ToolCall(
                        "e",
                        "t",
                        "c",
                        "remember",
                        {"scope": "shared", "kind": "fact", "text": "no"},
                        Replay.SAFE,
                    )
                )
            ).is_error
            assert (await client.delete("/api/bots/rose", params={})).status_code == 400
            assert (
                await client.request(
                    "DELETE", "/api/bots/rose", json={"request_id": "del"}
                )
            ).status_code == 200
            assert not (tmp_path / "bots/rose.json").exists()


async def test_renamed_bot_owns_goal_and_wake(tmp_path: Path) -> None:
    clock = Clock(1)
    async with SQLiteStore(tmp_path, clock) as store:
        await setup(store)
        await Bots(store, "iris").setup("script", ["item_open", "follow_up"])
        tools = Registry(Items("iris"), Timers())
        runtime = Runtime(store, ChatAgent(FakeModel()), tools, Policy())
        await runtime.submit("s", "main", "one", "project")
        for tool, params in [
            ("item_open", {"title": "test", "state": {}}),
            ("follow_up", {"in": 10, "note": "ready"}),
        ]:
            (queued,) = (await store.snapshot("s")).turns
            turn = await store.start_run(queued.id)
            assert turn
            run = Run(runtime, turn, await store.thread_events("s", turn.thread))
            await run.reply(
                [{"type": "tool_use", "id": "t", "name": tool, "input": params}]
            )
            await run.settle()
            await run.reply([{"type": "text", "text": "ok"}])
        clock.advance_to(12)
        assert await fire_due(store) == 1
        events = await store.events_after("s", 0)
        assert [
            e.data["binding"]["kind"] for e in events if e.type == "turn.queued"
        ] == ["main", "item", "item"]
        assert {e.data["bot"]["name"] for e in events if e.type == "turn.queued"} == {
            "iris"
        }


async def test_bots_saved_before_harnesses_fold_with_defaults(tmp_path: Path) -> None:
    """The server's data directory has bot.changed events without harness or computer."""
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        old = profile("iris", ["recall"])
        await store.transaction(
            lambda db: emit(
                db, "_bots", "iris", "bot.changed", {"bot": old, "deleted": False}, 1
            )
        )
        bots = Bots(store, "iris")
        await bots.setup("script", ["recall"])
        folded = await store.transaction(definitions, read=True)
        assert folded == {"iris": old | DEFAULTS}
        turn, _ = await Runtime(store, ChatAgent(FakeModel())).submit(
            "s", "main", "one", "hi"
        )
        queued = (await store.thread_events("s", "main"))[0]
        assert queued.turn == turn.id and queued.type == "turn.queued"
        assert queued.data["bot"] == folded["iris"]
        assert "computer" not in queued.data


async def test_a_saved_bot_gets_later_tools_once(tmp_path: Path) -> None:
    old = ["item_open", "recall"]

    def tools(db: sqlite3.Connection) -> dict[str, list[str]]:
        return {name: bot["tools"] for name, bot in definitions(db).items()}

    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        await Bots(store, "iris").setup("script", old)

        def helper(db: sqlite3.Connection) -> None:
            bot = DEFAULTS | profile("reader", ["recall"])
            data = {"bot": bot, "deleted": False}
            emit(db, "_bots", "reader", "bot.changed", data, 1)

        await store.transaction(helper)
        # The next version starts with two more tools; only who follows items gets them.
        new = [*old, "plan_set", "step_done"]
        await Bots(store, "iris").setup("script", new)
        assert await store.transaction(tools) == {
            "iris": ["item_open", "plan_set", "recall", "step_done"],
            "reader": ["recall"],
        }

        def without(db: sqlite3.Connection) -> None:
            bot = definitions(db)["iris"] | {"tools": old}
            data = {"bot": bot, "deleted": False}
            emit(db, "_bots", "iris", "bot.changed", data, 2)

        await store.transaction(without)
        await Bots(store, "iris").setup("script", new)
        assert (await store.transaction(tools))["iris"] == old
