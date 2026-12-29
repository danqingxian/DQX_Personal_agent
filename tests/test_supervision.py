import asyncio
from contextlib import aclosing
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Delta, Run
from tests.fake import FakeModel
from tests.test_runtime import Clock


async def test_claim_failure_interrupts_the_host(tmp_path: Path) -> None:
    class BrokenClock:
        def now(self) -> float:
            raise OSError("clock unavailable")

    async with SQLiteStore(tmp_path, Clock()) as store:
        await store.accept_turn("s", "a", "1", "hello")

    async with SQLiteStore(tmp_path, BrokenClock()) as store:
        async with asyncio.timeout(3) as deadline:
            with pytest.raises(ExceptionGroup) as failure:
                async with Runtime(store, ChatAgent(FakeModel())):
                    await asyncio.Event().wait()
        assert not deadline.expired()
        assert failure.value.subgroup(OSError)


async def test_second_thread_start_precedes_its_preview(tmp_path: Path) -> None:
    second_preview = asyncio.Event()

    class Streaming:
        async def run(self, run: Run) -> None:
            await run.preview(0, run.turn.thread)
            if run.turn.thread == "b":
                second_preview.set()
            await asyncio.Event().wait()

    async with (
        asyncio.timeout(3),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, Streaming()) as runtime,
        aclosing(runtime.subscribe("s", 0)) as stream,
    ):
        first, _ = await runtime.submit("s", "a", "1", "hello")
        while not isinstance(frame := await anext(stream), Delta):
            continue
        assert frame.turn == first.id

        # Keep the stream suspended at the first preview until the next one exists.
        second, _ = await runtime.submit("s", "b", "2", "hello")
        await second_preview.wait()
        started = False
        while not isinstance(frame := await anext(stream), Delta):
            if frame.turn == second.id and frame.type == "turn.started":
                started = True
        assert frame.turn == second.id
        assert started
