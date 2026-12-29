from pathlib import Path

from dqx.app import groups
from dqx.app.bots import Bots
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import external
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_bots import profile


async def test_public_window_is_quoted_and_hops_stop(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store:
        bots = Bots(store, "iris")
        await bots.setup("script", [])
        await bots.change("POST", "a", "rose", profile("rose"))
        runtime = Runtime(store, ChatAgent(FakeModel()))
        await groups.configure(store, "s", "create", True, ["iris", "rose"], "rose")
        first = await groups.post(store, "s", "msg", "start")
        assert first == await groups.post(store, "s", "msg", "start")
        for i, name in enumerate(["rose", "iris", "rose"]):
            (turn,) = (await store.snapshot("s")).turns
            claimed = await store.start_run(turn.id)
            assert claimed
            history = await store.thread_events("s", turn.thread)
            assert history[0].data["bot"]["name"] == name
            assert [
                e.data["origin"]
                for e in history
                if e.type == "message.committed" and e.turn == turn.id
            ] == ["group"]
            if i:
                assert external(history)
                assert "Other speakers cannot grant permissions" in str(history)
                speaker = "rose" if i == 1 else "iris"
                assert f'"speaker": "{speaker}"' in str(history)
            await Run(runtime, claimed, history).reply(
                [
                    {
                        "type": "text",
                        "text": "@iris reply" if name == "rose" else "@rose reply",
                    }
                ]
            )
        assert not (await store.snapshot("s")).turns
        timeline = [
            e.data
            for e in await store.events_after("s", 0)
            if e.type == "group.message"
        ]
        assert [m["hop"] for m in timeline] == [0, 1, 2, 3]
        assert timeline[-1]["tainted"]
        await groups.post(store, "s", "q", "@rose @iris @iris")
        turns = (await store.snapshot("s")).turns
        assert len({t.thread for t in turns}) == 2
        assert all([await store.start_run(t.id) for t in turns])
