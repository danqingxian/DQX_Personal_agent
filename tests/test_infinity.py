"""The parts of the WebArena-Infinity runner that turn raw calls into numbers."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from evals.infinity import meter
from evals.infinity.dqx_arm import WithoutThinking
from evals.infinity.meter import Meter
from evals.infinity.summary import mcnemar, summarize

STREAM = "".join(
    f"data: {json.dumps(event)}\n\n"
    for event in (
        {
            "type": "message_start",
            "message": {
                "model": "m",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 90},
            },
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "thinking_delta", "thinking": "Let me see"},
        },
        {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 7}},
    )
)
PLAIN = json.dumps(
    {
        "model": "m",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 90},
        },
    }
)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, text: str) -> None:
        self.data = text.encode()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.data), 13):
            yield self.data[start : start + 13]


@pytest.mark.parametrize("body", [STREAM, PLAIN])
async def test_both_protocols_are_counted_alike_and_refusals_are_kept_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setenv("INFINITY_LEDGER", str(tmp_path / "ledger"))
    monkeypatch.setattr(meter, "WAITS", (0, 0))
    answers = [429, 200, 429, 429]

    async def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answers.pop(0), stream=Chunks(body))

    wire = Meter(tmp_path, 5, RuntimeError("Call limit"))
    wire.inner = httpx.MockTransport(answer)
    async with httpx.AsyncClient(transport=WithoutThinking(wire)) as http:
        text = (await http.post("http://proxy.test", json={})).text
        assert "Let me see" not in text and len(text.splitlines()) >= 1
        with pytest.raises(RuntimeError):
            await http.post("http://proxy.test", json={})
    [call] = [json.loads(x) for x in (tmp_path / "calls.jsonl").open()]
    assert [call[k] for k in ("model", "input", "cached", "output")] == [
        "m",
        100,
        90,
        7,
    ]
    refused = [json.loads(x) for x in (tmp_path / "refused.jsonl").open()]
    assert [r.get("status") for r in refused] == [429, 429, 429, None]
    assert len((tmp_path / "ledger").read_text().splitlines()) == 1


def test_the_summary_pairs_arms_by_task_and_counts_false_claims() -> None:
    assert mcnemar([(0, 1)] * 6 + [(1, 1)]) == (6, 0, 0.03125)
    rows = [
        {
            "arm": arm,
            "app": "a",
            "task": str(task),
            "passed": arm == "B1" or task > 1,
            "claimed": True,
            "calls": 10 if arm == "B0" else 5,
            "end": "x",
            "model": ["m"],
        }
        for arm in ("B0", "B1")
        for task in range(4)
    ]
    # A crashed run has no actions to report and nobody reports cached tokens.
    rows[0]["actions"] = None
    for row in rows[1:]:
        row["actions"] = 4
    text = summarize(rows)
    assert "\n    actions             4.00 ->      4.00" in text
    assert "cached        not reported by both" in text
    assert "only B1 solved 2, only B0 solved 0" in text
    assert "10.00 ->      5.00 (-50%)" in text
    assert "solved by both (2 tasks)" in text
    [claims] = [x for x in text.splitlines() if x.startswith("false_claim")]
    assert claims.split() == ["false_claim", "0.50", "0.00"]
