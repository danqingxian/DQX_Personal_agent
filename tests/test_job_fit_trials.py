import json
from collections import Counter
from pathlib import Path

import httpx
import pytest

from dqx.harness.usage import Rates
from evals.job_fit import Data, inputs
from evals.job_fit_trials import grade, plan, review, run, trial

URL = "https://trial.invalid"
KEY = "mock-secret"


def reply(block: Data, stop: str = "end_turn") -> httpx.Response:
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 90}}},
        {"type": "content_block_start", "content_block": block, "index": 0},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop},
            "usage": {"output_tokens": 50},
        },
        {"type": "message_stop"},
    ]
    return httpx.Response(
        200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events)
    )


def ranking(profile: str) -> Data:
    return {
        "name": "rank_jobs",
        "type": "tool_use",
        "id": "rank",
        "input": {"jobs": inputs(profile, extracted=True)["jobs"]},
    }


def answer(case: Data) -> Data:
    return case["expected"] | {"basis": case["basis"]}


async def test_paired_workspaces_and_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = plan("fake", Rates())
    prompts = {
        text: profile
        for profile, case in manifest["cases"].items()
        for text in case["prompts"].values()
    }
    paired: Counter[tuple[str, bool]] = Counter()

    def simulated(request: httpx.Request) -> httpx.Response:
        wire = json.loads(request.content)
        messages = wire["messages"]
        prompt = messages[0]["content"][0]["text"]
        profile = prompts[prompt]
        tools = [t["name"] for t in wire.get("tools", [])]
        if len(messages) == 1:
            paired[prompt, bool(tools)] += 1
            if tools == ["rank_jobs"]:
                return reply(ranking(profile), "tool_use")
        elif tools != ["rank_jobs"] or messages[-1]["content"][0]["is_error"]:
            return httpx.Response(400)
        return reply(
            {"type": "text", "text": json.dumps(answer(manifest["cases"][profile]))}
        )

    monkeypatch.setenv("DQX_MODEL_BASE_URL", URL)
    monkeypatch.setenv("DQX_MODEL_API_KEY", KEY)
    folder = tmp_path / "batch"
    await run(folder, manifest, 0.5, transport=httpx.MockTransport(simulated))
    report = review(folder)
    assert len(paired) == 8 and set(paired.values()) == {3}
    assert len(report["results"]) == 24 and all(
        row["status"] == "pass" for row in report["results"]
    )
    assert report["attempts"] == report["usage"]["calls"] == 36
    assert report["usage"]["input_tokens"] == 90 * 36
    assert report["unknown_usage_requests"] == 0
    assert all(KEY not in file.read_text() for file in folder.glob("*.json"))
    with pytest.raises(FileExistsError):
        await run(folder, manifest, 0.5, transport=httpx.MockTransport(simulated))
    (folder / f"{manifest['trials'][0]['id']}.json").unlink()
    assert review(folder)["results"][0]["status"] == "missing"


@pytest.mark.parametrize("truncated", [True, False])
async def test_no_tool_arm_and_provider_limits(truncated: bool) -> None:
    manifest = plan("fake", Rates())
    case = next(item for item in manifest["trials"] if not item["tool"])
    attempts = 0

    def repeated(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return reply(
            ranking(case["profile"]) | {"id": str(attempts)},
            "max_tokens" if truncated else "tool_use",
        )

    receipt = await trial(
        manifest,
        case,
        base_url=URL,
        api_key=KEY,
        transport=httpx.MockTransport(repeated),
    )
    assert attempts == len(receipt["requests"]) == (1 if truncated else 2)
    assert receipt["error"] == "trial_limit"
    assert grade(receipt, manifest["cases"][case["profile"]])["status"] == "incomplete"
    states = [
        e["data"]["state"] for e in receipt["trace"] if e["type"] == "tool.result"
    ]
    assert states == ([] if truncated else ["DENIED", "DENIED"])
    assert not any(e["type"] == "tool.started" for e in receipt["trace"])


def test_wrong_basis_and_arithmetic_are_independent() -> None:
    case = plan("fake", Rates())["cases"]["backend"]
    good = answer(case)
    receipt: Data = {"trace": [], "terminal": "turn.succeeded", "tool": False}
    wrong = json.loads(json.dumps(good))
    wrong["basis"]["B1"][0][2] = "TS"
    result = grade(receipt | {"answer": json.dumps(wrong)}, case)
    assert result["status"] == "fail" and not result["checks"]["labels"]
    assert result["checks"]["formula"] and result["checks"]["scores"]
    bad_score = good | {"ranked": [["M4", 74], *good["ranked"][1:]]}
    result = grade(receipt | {"answer": json.dumps(bad_score)}, case)
    assert result["checks"]["labels"] and result["checks"]["order"]
    assert not result["checks"]["scores"] and not result["checks"]["formula"]
    assert (
        grade(receipt | {"tool": True, "answer": json.dumps(good)}, case)["status"]
        == "fail"
    )
    assert grade(receipt | {"answer": "not json"}, case)["status"] == "ungraded"


async def test_no_usage_receipt_reserves_budget_and_keeps_unrun_denominator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = plan("fake", Rates(0, 0, 1))
    monkeypatch.setenv("DQX_MODEL_BASE_URL", URL)
    monkeypatch.setenv("DQX_MODEL_API_KEY", KEY)
    folder = tmp_path / "partial"
    await run(
        folder,
        manifest,
        0.007,
        transport=httpx.MockTransport(lambda _: httpx.Response(400)),
    )
    results = review(folder)
    assert results["attempts"] == results["unknown_usage_requests"] == 1
    assert results["results"][0]["reason"] == "model_request"
    assert Counter(r["status"] for r in results["results"]) == {
        "incomplete": 1,
        "missing": 23,
    }
