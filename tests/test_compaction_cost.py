import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.context import SYSTEM
from dqx.model.client import ModelError, Reply
from dqx.runtime.types import Message
from evals import compaction_cost, long_chat
from tests.fake import checkpoint


class Script:
    model = "script"

    def __init__(self) -> None:
        self.systems: list[str] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if system.startswith(SYSTEM):
            self.systems.append(system)
            current = messages[-1]["content"][-1]["text"]
            answer = long_chat.QUESTIONS.get(current, "收到")
            usage = {"input_tokens": len(str(messages)), "output_tokens": 5}
        else:
            answer = "[]" if system.startswith("Extract") else checkpoint("摘要")
            usage = {
                "input_tokens": 4000,
                "cache_read_input_tokens": 300,
                "output_tokens": 10,
            }
        yield Reply([{"type": "text", "text": answer}], "end_turn", usage)


@pytest.mark.parametrize("cold", [False, True])
async def test_every_call_is_counted_once_by_turn_and_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cold: bool
) -> None:
    script = Script()
    monkeypatch.setattr(compaction_cost, "Client", lambda *args: script)
    argv = ["compaction_cost", "--output", str(tmp_path), "--days", "6"]
    monkeypatch.setattr(sys, "argv", argv + ["--cold"] * cold)
    for key in ("DQX_MODEL_BASE_URL", "DQX_MODEL_API_KEY", "DQX_MODEL"):
        monkeypatch.setenv(key, "script")
    await compaction_cost.main()
    report = json.loads((tmp_path / "compaction_cost.json").read_text())
    on, off = report["on"], report["off"]
    assert report["turns"] == len(compaction_cost.script(6)) == 14
    # Each arm has its own nonce; a cold one is renewed every turn.
    assert len(set(script.systems)) == (2 * report["turns"] if cold else 2)
    assert off["stages"]["reply"]["calls"] == on["stages"]["reply"]["calls"] == 14
    assert on["compactions"] > 0 and off["compactions"] == 0
    assert on["stages"]["flush"]["calls"] == on["compactions"]
    assert on["stages"]["checkpoint"]["calls"] == on["compactions"]
    for row in (off, on):
        assert sum(s["calls"] for s in row["stages"].values()) == row["usage"]["calls"]
        assert row["spent_usd_by_turn"][-1] == pytest.approx(row["usage"]["cost_usd"])


def test_the_four_day_script_is_long_chat_s_own() -> None:
    assert compaction_cost.script(4) == long_chat.SCRIPT


def test_compacting_pays_from_the_length_where_it_stays_no_dearer() -> None:
    assert compaction_cost.crossover([1, 2, 3, 4], [2, 2, 5, 3]) == 4
    assert compaction_cost.crossover([1, 2], [1, 1]) == 1
    assert compaction_cost.crossover([1, 2], [2, 3]) is None


class Dropped(Script):
    """The first reply stream breaks before the provider reports usage."""

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if system.startswith(SYSTEM) and not self.systems:
            self.systems.append(system)
            raise ModelError("Model stream failed")
        async for part in super().stream(system, messages, tools):
            yield part


async def test_a_dropped_stream_is_counted_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Dropped()
    monkeypatch.setattr(compaction_cost, "Client", lambda *args: script)
    argv = ["compaction_cost", "--output", str(tmp_path), "--days", "4"]
    monkeypatch.setattr(sys, "argv", argv)
    for key in ("DQX_MODEL_BASE_URL", "DQX_MODEL_API_KEY", "DQX_MODEL"):
        monkeypatch.setenv(key, "script")
    await asyncio.wait_for(compaction_cost.main(), 10)
    report = json.loads((tmp_path / "compaction_cost.json").read_text())
    dropped = [r for r in (report["off"], report["on"]) if r["unknown_usage_calls"]]
    assert [r["unknown_usage_calls"] for r in dropped] == [1]
    assert dropped[0]["stages"]["reply"]["calls"] == 13
    assert len(dropped[0]["input_tokens_by_turn"]) == 12
