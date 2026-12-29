from pathlib import Path

from dqx.harness.agent import ChatAgent
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def test_usage_survives_restart_and_blocks_only_until_tomorrow(
    tmp_path: Path,
) -> None:
    clock = Clock()
    reply = Reply(
        [{"type": "text", "text": "answer"}],
        "end_turn",
        {
            "input_tokens": 10,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5,
            "output_tokens": 2,
        },
    )
    model = FakeModel(reply, reply, reply)
    rates = Rates(input=2, cached=1, output=4)
    async with (
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model, usage=Usage(store), rates=rates)) as runtime,
    ):
        for i in range(2):
            await runtime.submit("s", "thread", str(i), "ask")
        await until_done(runtime, count=2)
    async with SQLiteStore(tmp_path, clock) as store:
        usage = Usage(store, daily_usd=0.000078)
        assert await usage.daily() == {
            "calls": 2,
            "input_tokens": 36,
            "cache_creation_input_tokens": 6,
            "cache_read_input_tokens": 10,
            "output_tokens": 4,
            "cost_usd": 0.000078,
        }
        async with Runtime(
            store, ChatAgent(model, usage=usage, rates=rates)
        ) as runtime:
            await runtime.submit("s", "other", "blocked", "one more")
            failed = (await until_done(runtime, count=3))[-1]
            assert (
                failed.type == "turn.failed"
                and failed.data["error"]["code"] == "daily_budget"
            )
            assert len(model.calls) == 2
            clock.time = 86400
            assert (await usage.daily())["calls"] == 0
            await runtime.submit("s", "other", "new-day", "try again")
            assert (await until_done(runtime, after=failed.id))[
                -1
            ].type == "turn.succeeded"
            assert (await usage.daily())["calls"] == 1
