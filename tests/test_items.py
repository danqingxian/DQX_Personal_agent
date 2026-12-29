import asyncio
import hashlib
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app import items
from dqx.app.commands import setup
from dqx.app.http import create_app
from dqx.app.quarantine import Quarantine
from dqx.app.timers import Timers, fire_due
from dqx.app.watches import Watches
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_http import AUTH
from tests.test_runtime import FlakyAgent, until_done
from tests.test_watches import Reader


def test_item_tools_explain_the_stage_shown_on_the_board() -> None:
    descriptions = {
        d["name"]: d["description"] for d in items.Items("writer").definitions
    }
    for name in ("item_open", "item_update"):
        assert "state.stage" in descriptions[name]
        assert "short phrase" in descriptions[name]


def runtime_for(store: SQLiteStore) -> Runtime:
    return Runtime(
        store, FlakyAgent(0), Registry(items.Items("writer"), Timers()), Policy()
    )


async def claim(runtime: Runtime, key: str) -> Run:
    turn = await runtime.store.start_run(key)
    assert turn
    return Run(
        runtime, turn, await runtime.store.thread_events(turn.session, turn.thread)
    )


async def open_goal(store: SQLiteStore) -> dict[str, Any]:
    await setup(store)
    runtime = runtime_for(store)
    queued, _ = await runtime.submit("s", "main", "start", "apply")
    run = await claim(runtime, queued.id)
    await run.reply(
        [
            {
                "type": "tool_use",
                "id": "new",
                "name": "item_open",
                "input": {"title": "Job", "state": {"stage": "applied"}},
            }
        ]
    )
    await run.settle()
    await run.reply([{"type": "text", "text": "opened"}])
    return next(
        e.data for e in await store.events_after("s", 0) if e.type == "item.updated"
    )


async def victim(path: Path) -> None:
    async with SQLiteStore(path, Clock(1)) as store:
        await open_goal(store)


@pytest.mark.parametrize(
    "point,committed", [("item.before_commit", False), ("tool.recorded", True)]
)
async def test_item_and_result_share_commit(
    tmp_path: Path, point: str, committed: bool
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_items import victim;asyncio.run(victim(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": point},
    )
    assert await process.wait() == KILLED
    async with SQLiteStore(tmp_path, Clock(33)) as store:
        events = await store.events_after("s", 0)
        assert len([e for e in events if e.type == "tool.result"]) == int(committed)
        assert await store.transaction(
            lambda db: db.execute("SELECT count(*) FROM items").fetchone()[0], read=True
        ) == int(committed)
        run = await claim(runtime_for(store), str(events[0].turn))
        await run.settle()
        assert [e.type for e in run.history()].count("item.updated") == 1
        assert [e.type for e in run.history()].count("tool.result") == 1


@pytest.mark.parametrize(
    "stale",
    [
        {"expected_revision": 1},
        {},
        {"expected_revision": True},
        {"expected_revision": "1"},
    ],
)
async def test_item_close_respects_the_goal_seen_by_the_agent(
    tmp_path: Path, stale: dict[str, Any]
) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        item = await open_goal(store)
        (queued,) = await store.open_turns()
        run = await claim(runtime_for(store), queued.id)
        assert "applied" in await items.context(store, run.turn)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "reminder",
                    "name": "follow_up",
                    "input": {"in": 60, "note": "check status"},
                }
            ]
        )
        await run.settle()
        await items.owner(
            store,
            item["id"],
            "edit",
            "extend",
            {"expected_revision": 1, "state": {"stage": "follow up with recruiter"}},
        )

        async def close(key: str, args: dict[str, Any]) -> dict[str, Any]:
            await run.reply(
                [
                    {
                        "type": "tool_use",
                        "id": key,
                        "name": "item_close",
                        "input": {"outcome": "done", **args},
                    }
                ]
            )
            await run.settle()
            result = [e for e in run.history() if e.type == "tool.result"][-1]
            return result.data["result"]

        failure = await close("original", stale)
        assert failure["is_error"]
        if type(stale.get("expected_revision")) is not int:
            assert "expected_revision" in failure["content"]
        history = await store.events_after("s", 0)
        board = items.snapshot(history, history[-1].id)
        (current,) = board["items"]
        assert current["status"] == "open" and current["revision"] == 2
        assert current["state"]["stage"] == "follow up with recruiter"
        assert len(board["timers"]) == 1
        assert not (await close("rechecked", {"expected_revision": 2}))["is_error"]
        history = await store.events_after("s", 0)
        board = items.snapshot(history, history[-1].id)
        assert board["items"][0]["status"] == "done"
        assert not board["timers"]


async def test_item_board_and_timer_after_pause(tmp_path: Path) -> None:
    clock = Clock(1)
    async with SQLiteStore(tmp_path, clock) as store:
        item = await open_goal(store)
        runtime = runtime_for(store)
        (queued,) = (await store.snapshot("s")).turns
        run = await claim(runtime, queued.id)
        assert "applied" in await items.context(store, run.turn)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "wake",
                    "name": "follow_up",
                    "input": {"in": 4, "note": "check"},
                }
            ]
        )
        await run.settle()
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            path = "/api/items/" + item["id"]
            edit = {"request_id": "edit", "expected_revision": 1, "title": "New"}
            updated = (await client.patch(path, json=edit)).json()["item"]
            assert updated["revision"] == 2
            assert (
                await client.patch(path, json=edit | {"request_id": "stale"})
            ).status_code == 409
            await run.reply(
                [
                    {
                        "type": "tool_use",
                        "id": "stale",
                        "name": "item_update",
                        "input": {"state": {}, "expected_revision": 1},
                    }
                ]
            )
            await run.settle()
            assert [e for e in run.history() if e.type == "tool.result"][-1].data[
                "result"
            ]["is_error"]
            await run.reply([{"type": "text", "text": "done"}])
            pause = await client.post(
                path + "/pause", json={"request_id": "pause", "expected_revision": 2}
            )
            assert pause.json()["item"]["status"] == "paused"
            clock.advance_to(60)
            assert await fire_due(store) == 0
            await client.post(
                path + "/resume", json={"request_id": "resume", "expected_revision": 3}
            )
            assert await fire_due(store) == 1
            snapshot = await store.snapshot("s")
            (wake,) = snapshot.turns
            assert [
                m["origin"]
                for m in snapshot.messages
                if m["thread"] == item["thread"]
                and m["role"] == "user"
                and m["content"][0]["type"] == "text"
            ] == ["item", "timer"]
            current_context = await items.context(store, wake)
            assert "apply" in current_context and "New" in current_context
            assert (await client.patch(path, json=edit)).json()["item"] == updated
            current = (await client.get(path)).json()["item"]
            for suffix in ("items", "snapshot"):
                assert (await client.get("/api/sessions/s/" + suffix)).json()[
                    "items"
                ] == [current]
            closed = await client.post(
                path + "/close",
                json={"request_id": "close", "outcome": "done", "expected_revision": 4},
            )
            assert closed.json()["item"]["status"] == "done"


@pytest.mark.parametrize("outcome", ["done", "dropped"])
async def test_snapshot_replays_watch_additions_and_item_closure(
    tmp_path: Path, outcome: str
) -> None:
    clock = Clock(0)
    reader = Reader()
    watches = Watches(reader)
    watch = {
        "type": "tool_use",
        "id": "news",
        "name": "watch_add",
        "input": {
            "kind": "page",
            "url": "https://fixtures.test/news",
            "prompt": "jobs",
        },
    }
    async with SQLiteStore(tmp_path, clock) as store:
        item = await open_goal(store)
        (queued,) = (await store.snapshot("s")).turns
        runtime = Runtime(store, FlakyAgent(0), Registry(Timers(), watches))
        main, _ = await runtime.submit("s", "main", "monitor", "watch")
        run = await claim(runtime, main.id)
        await run.reply([watch])
        await run.settle()
        await run.reply([{"type": "text", "text": "watching"}])
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            path = "/api/sessions/s/snapshot"
            before = (await client.get(path)).json()
            (standalone,) = before["watches"]
            assert standalone["item"] is None
            run = await claim(runtime, queued.id)
            await run.reply(
                [
                    watch,
                    {
                        "type": "tool_use",
                        "id": "wake",
                        "name": "follow_up",
                        "input": {"in": 10, "note": "check"},
                    },
                ]
            )
            await run.settle()
            await run.reply([{"type": "text", "text": "ready"}])
            await items.owner(
                store, item["id"], "pause", "pause", {"expected_revision": 1}
            )

            # Polling changes internal scheduling even when no public watch changes.
            clock.advance_to(300)
            reader.page = "changed"
            await watches.poll(
                store,
                Quarantine(FakeModel('{"relevant":false}'), Usage(store), Rates()),
            )
            paused = (await client.get(path)).json()
            events = await store.events_after("s", before["cursor"])
            assert events[-1].id == paused["cursor"]
            assert any(
                e.type == "watch.checked" and e.data["id"] == standalone["id"]
                for e in events
            )
            (added,) = [e.data for e in events if e.type == "watch.added"]
            (armed,) = [e.data for e in events if e.type == "timer.armed"]
            assert added["item"] == armed["item"] == item["id"]
            assert paused["watches"] == before["watches"] + [added]
            assert paused["timers"] == before["timers"] + [armed]

            await items.owner(
                store,
                item["id"],
                "close",
                "close",
                {"expected_revision": 2, "outcome": outcome},
            )
            closed = (await client.get(path)).json()
            (event,) = await store.events_after("s", paused["cursor"])
            assert event.id == closed["cursor"] and event.type == "item.updated"
            assert event.data["status"] == outcome
            for key in ("watches", "timers"):
                assert closed[key] == [
                    row for row in paused[key] if row["item"] != event.data["id"]
                ]


async def test_waiting_item_does_not_block_main(tmp_path: Path) -> None:
    async with asyncio.timeout(4), SQLiteStore(tmp_path, Clock(1)) as store:
        await open_goal(store)
        runtime = runtime_for(store)
        (queued,) = (await store.snapshot("s")).turns
        run = await claim(runtime, queued.id)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "approval",
                    "name": "schedule",
                    "input": {"cron": "0 8 * * *", "note": "check"},
                }
            ]
        )
        await run.settle()
        before = await store.snapshot("s")
        assert len(before.interactions) == 1
        async with runtime:
            main, created = await runtime.submit("s", "main", "other", "hello")
            assert created and main.id != queued.id
            events = await until_done(runtime, before.cursor)
            assert events[-1].turn == main.id
            assert (await store.snapshot("s")).interactions == before.interactions


async def test_open_transfers_the_original_request_and_retires_caller_tools(
    tmp_path: Path,
) -> None:
    from dqx.harness.policy import transferred
    from dqx.runtime.types import Replay, ToolCall

    async with SQLiteStore(tmp_path, Clock(1)) as store:
        item = await open_goal(store)
        events = await store.thread_events("s", "main")
        first = events[0]
        assert first.turn and transferred(events, first.turn)
        assert not transferred(events, "another-turn")
        target = await store.thread_events("s", item["thread"])
        assert "apply" in target[1].data["content"][0]["text"]
        turn, _ = await store.accept_turn("s", "main", "start", "apply")
        assert (
            Policy().decide(
                ToolCall("a", turn.id, "x", "follow_up", {}, Replay.SAFE), turn, events
            )
            == "deny"
        )


class JobPage(Reader):
    page = "We need a developer with Python experience."

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return [{"name": "fetch_url"}]


READ = {
    "type": "tool_use",
    "id": "read",
    "name": "fetch_url",
    "input": {"url": "https://fixtures.test/job"},
}
OPEN = {
    "type": "tool_use",
    "id": "open",
    "name": "item_open",
    "input": {"title": "Job", "state": {"stage": "评估中", "jd": "Python developer"}},
}


async def test_open_after_read_passes_work_to_first_item_request(
    tmp_path: Path,
) -> None:
    request = "Read the posting and open an item with the job description."
    model = FakeModel(
        Reply([READ], "tool_use", {}), Reply([OPEN], "tool_use", {}), "opened", "ready"
    )
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        memory = Memory(store)
        await memory.setup()
        tools = Registry(JobPage(), items.Items("writer"))
        agent = ChatAgent(
            model,
            tools.definitions,
            memory=memory,
            thread_context=lambda turn: items.context(store, turn),
        )
        runtime = Runtime(store, agent, tools)
        main, _ = await runtime.submit("s", "main", "start", request)
        await agent.run(await claim(runtime, main.id))
        (worker,) = (await store.snapshot("s")).turns
        assert worker.thread != main.thread
        await agent.run(await claim(runtime, worker.id))
        _, after_read, _, first_worker_call = model.calls
        assert JobPage.page in str(after_read)
        prompt = str(first_worker_call)
        assert request in prompt
        assert "评估中" in prompt and "Python developer" in prompt


@pytest.mark.parametrize("calls", [[OPEN, READ], [READ, OPEN]])
async def test_open_refuses_a_sibling_in_either_order(
    tmp_path: Path, calls: list[dict[str, Any]]
) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        await setup(store)
        runtime = Runtime(
            store, FlakyAgent(0), Registry(JobPage(), items.Items("writer"))
        )
        main, _ = await runtime.submit("s", "main", "start", "Track this job")
        run = await claim(runtime, main.id)
        await run.reply(calls)
        await run.settle()
        snapshot = await store.snapshot("s")
        results = {r["name"]: r["result"] for r in snapshot.tool_runs}
        assert results["item_open"]["is_error"]
        assert not results["fetch_url"]["is_error"]
        assert not any(e.type == "item.updated" for e in run.history())
        assert [turn.id for turn in snapshot.turns] == [main.id]


async def test_snapshot_keeps_earlier_compactions(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        runtime = runtime_for(store)
        queued, _ = await runtime.submit("s", "main", "start", "hello")
        run = await claim(runtime, queued.id)
        done = {"through": 0, "summary": "Asked for a brief", "tainted": True}
        await run.record("context.compacted", done)
        (event,) = [
            e
            for e in await store.thread_events("s", "main")
            if e.type == "context.compacted"
        ]
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            snapshot = (await client.get("/api/sessions/s/snapshot")).json()
        assert snapshot["compactions"] == [
            {
                "id": event.id,
                "thread": "main",
                "turn": queued.id,
                "at": event.at,
                "summary": "Asked for a brief",
                "tainted": True,
            }
        ]
