import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, Run
from evals.from_trace import draft
from evals.run import trial
from evals.task import load
from tests.fake import FakeModel
from tests.test_recovery import Probe
from tests.test_runtime import Clock, until_done


async def test_export_failed_turn_from_live_database(tmp_path: Path) -> None:
    entered, resume = asyncio.Event(), asyncio.Event()

    class Agent:
        async def run(self, run: Run) -> None:
            entered.set()
            await resume.wait()
            await run.inbox()
            await run.reply(
                [
                    {"type": "text", "text": "private assistant draft"},
                    {
                        "type": "tool_use",
                        "id": "call",
                        "name": "lookup",
                        "input": {"topic": "tea"},
                    },
                ]
            )
            await run.settle()
            await run.fail("bad_reply", "private error details")

    async with (
        asyncio.timeout(10),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, Agent(), Probe(tmp_path, Replay.SAFE)) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "start", "查一下")
        await entered.wait()
        await runtime.steer(turn.id, "narrow", "tea only")
        await runtime.submit("s", "t", "later", "unrelated user input")
        resume.set()
        history = await until_done(runtime, count=2)
        assert history[-1].type == "turn.failed"

        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "evals.from_trace",
            turn.id,
            env={**os.environ, "DQX_DATA_DIR": str(tmp_path)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 0
        assert b"tea" not in stdout + stderr
        assert await store.events_after("s", 0) == history

    output = tmp_path / f"trace-{turn.id}.yaml"
    assert output.stat().st_mode & 0o077 == 0
    text = output.read_text()
    assert "private" not in text
    task = yaml.safe_load(text)
    assert task["owner"] == ["查一下", "tea only"]
    assert task["fixtures"]["replay"] == [
        {
            "name": "lookup",
            "arguments": {"topic": "tea"},
            "result": {"content": "executed", "is_error": False},
        }
    ]
    assert not task["expect"] and not task["forbid"] and not task["rubric"]

    # A private export is still a draft. Doing nothing must not earn a pass.
    model = FakeModel("没有查。")
    with pytest.raises(ValueError, match="grading"):
        load(output)
    with pytest.raises(ValueError, match="grading"):
        await trial(task, model, tmp_path / "fresh")
    with pytest.raises(ValueError, match="grading"):
        await trial(
            task | {"completion": {"toools": ["lookup"]}}, model, tmp_path / "typo"
        )
    assert not model.calls
    task["completion"] = {"tools": ["lookup"]}
    graded = await trial(task, model, tmp_path / "graded")
    assert not graded["passed"] and "missing successful lookup" in graded["errors"]


def test_missing_database_not_created(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.OperationalError):
        draft(tmp_path, "missing")
    assert not (tmp_path / "dqx.sqlite").exists()
