import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.context import SYSTEM
from dqx.model.client import Reply
from dqx.runtime.types import Message
from evals import long_chat
from tests.fake import checkpoint


class Script:
    model = "script"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if system == SYSTEM:
            current = messages[-1]["content"][-1]["text"]
            self.prompts.append(current)
            answer = long_chat.QUESTIONS.get(current, "收到")
            if current == long_chat.SCRIPT[-1]:
                answer = "2027-04-16"
            usage = {"input_tokens": len(str(messages)), "output_tokens": 5}
        else:
            answer = "[]" if system.startswith("Extract") else checkpoint("摘要")
            usage = {
                "input_tokens": 4000,
                "cache_read_input_tokens": 300,
                "output_tokens": 10,
            }
        yield Reply([{"type": "text", "text": answer}], "end_turn", usage)


async def test_long_chat_runs_same_prompts_and_counts_internal_costs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Script()
    monkeypatch.setattr(long_chat, "Client", lambda *args: script)
    monkeypatch.setattr(sys, "argv", ["long_chat", "--output", str(tmp_path)])
    for key in ("DQX_MODEL_BASE_URL", "DQX_MODEL_API_KEY", "DQX_MODEL"):
        monkeypatch.setenv(key, "script")
    await long_chat.main()
    assert script.prompts == [text for text in long_chat.SCRIPT for _ in range(2)]
    report = json.loads((tmp_path / "long_chat.json").read_text())
    on, off = report["on"], report["off"]
    assert on["compactions"] > 0 and off["compactions"] == 0
    assert on["final_input_tokens"] < off["final_input_tokens"]
    assert on["pass_rate"] == off["pass_rate"] == 0.75
    assert on["usage"]["calls"] + off["usage"]["calls"] < 50
    for row in (off, on):
        inputs = row["input_tokens_by_turn"]
        assert row["final_input_tokens"] == inputs[-1]
        assert row["peak_input_tokens"] == max(inputs)
        internal = 2 * row["compactions"]
        assert row["usage"]["calls"] == len(inputs) + internal
        assert row["usage"]["cost_usd"] > 0
        assert row["cache_read_share"] == 300 * internal / (
            sum(inputs) + 4300 * internal
        )
