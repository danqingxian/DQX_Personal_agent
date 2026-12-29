import json

import httpx
import pytest

from dqx.app.config import Config, OpenAI
from dqx.model.client import ModelError, Reply
from dqx.model.openai import Responses, translate


def sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


def done(output: list, status: str = "completed", **extra: object) -> dict:
    return {
        "type": f"response.{status}",
        "response": {
            "status": status,
            "output": output,
            "usage": {
                "input_tokens": 120,
                "input_tokens_details": {"cached_tokens": 100},
                "output_tokens": 30,
            },
            **extra,
        },
    }


async def run(body: bytes, status: int = 200, sent: list | None = None) -> list:
    def handle(request: httpx.Request) -> httpx.Response:
        if sent is not None:
            sent.append(json.loads(request.content))
        return httpx.Response(status, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        model = Responses(http, "https://example.test/v1", "sk-test", "gpt-6.3-astra")
        tools = [
            {"name": "add", "description": "Add.", "input_schema": {"type": "object"}}
        ]
        user = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
        return [part async for part in model.stream("Be brief.", user, tools)]


def test_messages_become_response_items() -> None:
    image = {"type": "base64", "media_type": "image/png", "data": "AAAA"}
    items = translate(
        [
            {"role": "user", "content": [{"type": "text", "text": "Q"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Looking."},
                    {"type": "tool_use", "id": "c1", "name": "shot", "input": {"x": 1}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "c1",
                        "content": [{"type": "image", "source": image}],
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "c2",
                        "content": "no",
                        "is_error": True,
                    }
                ],
            },
        ]
    )
    assert items == [
        {"role": "user", "content": [{"type": "input_text", "text": "Q"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "Looking."}]},
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "shot",
            "arguments": '{"x": 1}',
        },
        {
            "type": "function_call_output",
            "call_id": "c1",
            "output": [
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
            ],
        },
        {"type": "function_call_output", "call_id": "c2", "output": "Error: no"},
    ]


async def test_text_streams_and_usage_splits_cached_input() -> None:
    sent: list = []
    message = {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}
    parts = await run(
        sse(
            {"type": "response.output_text.delta", "delta": "Hel"},
            {"type": "response.output_text.delta", "delta": "lo"},
            done([{"type": "reasoning"}, message]),
        ),
        sent=sent,
    )
    assert parts[:2] == ["Hel", "lo"]
    reply = parts[2]
    assert isinstance(reply, Reply)
    assert reply.stop_reason == "end_turn"
    assert reply.content == [{"type": "text", "text": "Hello"}]
    assert reply.usage == {
        "input_tokens": 20,
        "cache_read_input_tokens": 100,
        "output_tokens": 30,
    }
    body = sent[0]
    assert body["instructions"] == "Be brief."
    assert body["reasoning"] == {"effort": "low"} and body["store"] is False
    assert body["tools"][0] == {
        "type": "function",
        "name": "add",
        "description": "Add.",
        "parameters": {"type": "object"},
        "strict": False,
    }


async def test_function_calls_become_tool_use() -> None:
    call = {
        "type": "function_call",
        "call_id": "c9",
        "name": "add",
        "arguments": '{"a": 2}',
    }
    reply = (await run(sse(done([call]))))[-1]
    assert reply.stop_reason == "tool_use"
    assert reply.content == [
        {"type": "tool_use", "id": "c9", "name": "add", "input": {"a": 2}}
    ]


async def test_output_cap_keeps_text_and_drops_half_calls() -> None:
    message = {"type": "message", "content": [{"type": "output_text", "text": "Part"}]}
    call = {"type": "function_call", "call_id": "c1", "name": "add", "arguments": "{}"}
    reply = (
        await run(
            sse(
                done(
                    [message, call],
                    "incomplete",
                    incomplete_details={"reason": "max_output_tokens"},
                )
            )
        )
    )[-1]
    assert reply.stop_reason == "max_tokens"
    assert reply.content == [{"type": "text", "text": "Part"}]


async def test_errors_hide_the_key_and_keep_usage() -> None:
    body = json.dumps(
        {"error": {"type": "invalid_request", "message": "bad key sk-test"}}
    )
    with pytest.raises(ModelError) as caught:
        await run(body.encode(), status=401)
    assert "sk-test" not in str(caught.value) and not caught.value.retryable
    with pytest.raises(ModelError, match="server_error"):
        await run(
            sse(
                {
                    "type": "response.failed",
                    "response": {"error": {"type": "server_error"}},
                }
            )
        )
    with pytest.raises(ModelError, match="Incomplete"):
        await run(sse({"type": "response.output_text.delta", "delta": "x"}))


def test_gpt_bots_are_charged_at_their_own_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DQX_OPENAI_API_KEY", raising=False)
    assert OpenAI.from_env() is None
    monkeypatch.setenv("DQX_OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DQX_OPENAI_OUTPUT_USD_PER_M", "41")
    gpt = OpenAI.from_env()
    assert (
        gpt
        and gpt.effort == "low"
        and gpt.rates.input == 8.0
        and gpt.rates.output == 41
    )
    monkeypatch.setenv("DQX_OPENAI_EFFORT", "loud")
    with pytest.raises(ValueError):
        OpenAI.from_env()
    for name, value in {
        "DQX_TOKEN_SHA256": "0" * 64,
        "DQX_PORT": "1",
        "DQX_DATA_DIR": "/tmp/x",
        "DQX_HOST": "localhost",
        "DQX_MODEL_BASE_URL": "https://example.test",
        "DQX_MODEL": "deepseek-flash",
        "DQX_MODEL_API_KEY": "k",
        "DQX_OPENAI_EFFORT": "low",
    }.items():
        monkeypatch.setenv(name, value)
    config = Config.from_env()
    assert config.rates_for("gpt-6.3-astra").output == 41
    assert config.rates_for("deepseek-flash") == config.rates
