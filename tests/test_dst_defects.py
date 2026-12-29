"""Kernel defects the simulator found, each reduced to its smallest schedule.

All of them failed on the kernel at 46fcccb5 and were fixed in #543. The seeds replay
them with `--kernel <a checkout of 46fcccb5>`.
"""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from dqx.runtime import runtime as kernel
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
    ToolState,
    TurnStatus,
)
from tests.test_runtime import Clock, until_done

TEXT = [{"type": "text", "text": "done"}]


@pytest.mark.parametrize(
    "operation", ["open_turns", "start_run", "thread_events", "renew", "release"]
)
async def test_one_disk_error_does_not_stop_the_other_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """`python -m tests.dst replay 4 --shrink`"""
    monkeypatch.setattr(kernel, "_RENEW_EVERY", 0.05)
    store = SQLiteStore(tmp_path, Clock())
    original = getattr(store, operation)
    failed = False

    async def fail_once(*args: object) -> object:
        nonlocal failed
        if not failed:
            failed = True
            raise sqlite3.OperationalError("disk I/O error")
        return await original(*args)

    monkeypatch.setattr(store, operation, fail_once)

    class Agent:
        async def run(self, run: Run) -> None:
            if run.turn.thread == "flaky" and run.number == 1:
                raise ConnectionError  # reaches release()
            await asyncio.sleep(0.2)  # reaches renew()
            await run.reply(TEXT)

    async with asyncio.timeout(5), store, Runtime(store, Agent()) as runtime:
        await runtime.submit("s", "flaky", "one", "hello")
        await runtime.submit("s", "other", "two", "hello")
        # A turn whose lease could not be released waits for it to expire.
        done = [e.type for e in await until_done(runtime)]
        assert failed and "turn.succeeded" in done


async def test_a_signal_from_another_process_is_not_missed(tmp_path: Path) -> None:
    """Run.wait promises to park nothing once a signal was raised since the last look.

    `python -m tests.dst replay 15009 --shrink`. The turn then sleeps to its deadline.
    """
    clock = Clock()
    looked, signalled = asyncio.Event(), asyncio.Event()
    ready = False

    class Agent:
        async def run(self, run: Run) -> None:
            if not ready:
                looked.set()
                await signalled.wait()
                if await run.wait("ready", deadline=1e9):
                    return
            await run.reply(TEXT)

    async with (
        asyncio.timeout(3),
        SQLiteStore(tmp_path, clock) as first,
        SQLiteStore(tmp_path, clock) as second,
        Runtime(first, Agent()) as runtime,
    ):
        await runtime.submit("s", "t", "one", "hello")
        await looked.wait()
        ready = True
        await Runtime(second, Agent()).signal("ready")
        signalled.set()
        await until_done(runtime)


async def test_deaths_after_new_work_do_not_use_up_the_retries(tmp_path: Path) -> None:
    """`python -m tests.dst replay 572 --shrink`: three model or tool errors in a long
    turn are enough, without any process dying."""
    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        turn, _ = await store.accept_turn("s", "t", "one", "hello")
        for number in range(3):
            run = await store.start_run(turn.id)
            assert run
            for call in await store.tool_calls(run):
                await store.mark(run, call, ToolState.RUNNING)
                await store.mark(run, call, ToolState.SUCCEEDED, ToolOutcome("ok"))
            if number:
                assert await store.apply(run) == "tool.applied"
            key = f"call-{number}"
            block = {"type": "tool_use", "id": key, "name": "read", "input": {}}
            call = ToolCall(key, turn.id, key, "read", {}, Replay.SAFE)
            await store.commit_reply(run, [block], [call])
            clock.time += 31  # the process dies here, one step further than last time
        again = await store.start_run(turn.id)
        assert again and again.status == TurnStatus.RUNNING
