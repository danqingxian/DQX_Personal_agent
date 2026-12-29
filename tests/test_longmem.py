import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.memory import Memory
from dqx.model.client import Reply
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from evals.clock import Clock
from evals.longmem import archive, evaluate, select
from evals.run import Meter
from tests.fake import FakeModel, checkpoint


def test_split_balanced_repeatable_and_interleaved() -> None:
    pool = [
        {"question_type": str(t), "question_id": f"{t}-{i}"}
        for t in range(6)
        for i in range(12)
    ]
    chosen = select(pool)
    assert chosen == select(pool)
    assert len({q["question_id"] for q in chosen}) == len(chosen) == 60
    for i in range(0, 60, 6):
        assert len({q["question_type"] for q in chosen[i : i + 6]}) == 6


async def test_archive_preserves_dates_full_exchanges_and_order(tmp_path: Path) -> None:
    clock = Clock(0)
    early = "2024/01/01 (Mon) 12:00"
    late = "2024/01/02 (Tue) 12:00"
    long = "a " * 5000 + "needle"
    exchange = [
        {"role": "user", "content": long},
        {"role": "assistant", "content": "noted"},
    ]
    first = [{"role": "assistant", "content": "hello"}, *exchange, *exchange]
    async with SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        model = Capture("[]", checkpoint("summary 1"), "[]", checkpoint("summary 2"))
        stats = await archive(
            memory,
            clock,
            {"haystack_dates": [late, early], "haystack_sessions": [exchange, first]},
            Meter(model),
        )
        assert stats == {
            "sessions": 2,
            "compactions": 2,
            "flushes": 2,
            "failures": 0,
            "facts": 0,
            "consolidations": 1,
        }
        assert "needle" in model.prompts[0] and early in model.prompts[0]
        assert "hello" not in model.prompts[0] and "hello" in model.prompts[1]
        assert late in model.prompts[2]
        assert not await memory.list()


class Capture(FakeModel):
    def __init__(self, *replies: str | Reply) -> None:
        super().__init__(*replies)
        self.prompts: list[str] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.prompts.append(json.dumps([system, messages, tools]))
        async for part in super().stream(system, messages, tools):
            yield part


async def test_real_recall_isolated_from_reference_and_results(tmp_path: Path) -> None:
    q = {
        "question_type": "knowledge-update",
        "question_id": "one",
        "question": "Describe?",
        "answer": "judgeOnly",
        "answer_session_ids": ["goldSession"],
        "haystack_dates": ["2024/01/01 (Mon) 12:00"],
        "haystack_sessions": [[{"role": "user", "content": "needle privateRecord"}]],
    }
    recall = Reply(
        [
            {
                "type": "tool_use",
                "id": "call",
                "name": "recall",
                "input": {"query": "needle"},
            }
        ],
        "tool_use",
        {"input_tokens": 20},
    )
    model = Capture(
        '[{"kind":"fact","text":"needle privateRecord","ids":[2]}]',
        checkpoint("summary"),
        recall,
        "myAnswer",
    )
    judge = Capture("PASS", "FAIL", "FAIL")
    judge.model = "judge"
    data = await evaluate([q], model, tmp_path, 1, judge)
    flush, summary, first, followup = model.prompts
    assert "privateRecord" in flush and "privateRecord" in summary
    assert "privateRecord" not in first and "privateRecord" in followup
    assert "judgeOnly" not in str(model.prompts) and "judgeOnly" in judge.prompts[-1]
    assert "goldSession" not in str(model.prompts)
    assert data["metrics"]["failures"] == {"model": 1}
    assert data["usage"]["calls"] == 7 and data["usage"]["cost_usd"] > 0
    row = json.loads((tmp_path / "trials.jsonl").read_text())
    assert row["archive"]["facts"] == 1 and row["archive"]["consolidations"] == 1
    assert row["answer"] == "myAnswer"
    assert "privateRecord" not in str(row) and "judgeOnly" not in str(row)


async def test_preflight_blocks_unreliable_grader(tmp_path: Path) -> None:
    judge = FakeModel("PASS", "PASS")
    judge.model = "judge"
    with pytest.raises(RuntimeError, match="calibration"):
        await evaluate([{}], FakeModel(), tmp_path, 1, judge)
    assert not await asyncio.to_thread(lambda: list(tmp_path.iterdir()))
