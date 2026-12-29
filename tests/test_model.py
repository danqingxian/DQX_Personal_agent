import json
import logging
import traceback
from pathlib import Path

import httpx
import pytest

from dqx.model.client import Client, ModelError, Reply

BASE = "https://model.invalid/anthropic"
KEY = "dummy-credential"
MESSAGES = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]


def sse(kind: str, **data: object) -> str:
    payload = json.dumps({"type": kind, **data}, ensure_ascii=False)
    return f"event: {kind}\ndata: {payload}\n\n"


USAGE = {
    "input_tokens": 10,
    "cache_creation_input_tokens": 3,
    "cache_read_input_tokens": 5,
}
PARTIAL = (
    sse("message_start", message={"usage": {**USAGE, "output_tokens": 1}})
    + sse("content_block_start", index=0, content_block={"type": "text", "text": ""})
    + sse("content_block_delta", index=0, delta={"type": "text_delta", "text": "你"})
    + sse("ping")
    + sse("content_block_delta", index=0, delta={"type": "text_delta", "text": "好"})
    + sse("content_block_stop", index=0)
    + sse(
        "message_delta",
        delta={"stop_reason": "end_turn"},
        usage={"output_tokens": 2},
    )
)


async def test_stream_request_deltas_reply_and_usage() -> None:

    body = PARTIAL + sse("message_stop")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == f"{BASE}/v1/messages"
        assert request.headers["x-api-key"] == KEY
        assert request.headers["anthropic-version"]
        payload = json.loads(request.content)
        assert payload["model"] == "example"
        assert payload["messages"] == MESSAGES
        assert payload["system"] == "system"
        assert payload["stream"] is True
        assert payload["max_tokens"] > 0
        return httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Client(http, BASE, KEY, "example")
        frames = [frame async for frame in client.stream("system", MESSAGES)]
    assert frames == [
        "你",
        "好",
        Reply(
            [{"type": "text", "text": "你好"}],
            "end_turn",
            {**USAGE, "output_tokens": 2},
        ),
    ]


@pytest.mark.parametrize(
    "failure", ["timeout", "connection", "status", "truncated", "error"]
)
async def test_model_errors_never_leak_or_retry(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failure == "timeout":
            raise httpx.ReadTimeout(KEY, request=request)
        if failure == "connection":
            raise httpx.ConnectError(KEY, request=request)
        if failure == "status":
            return httpx.Response(401, text=KEY)
        body = PARTIAL
        if failure == "error":
            body += sse("error", error={"type": "api_error", "message": KEY})
        return httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Client(http, BASE, KEY, "example")
        with pytest.raises(ModelError) as caught:
            _ = [frame async for frame in client.stream("system", MESSAGES)]
    assert calls == 1
    assert KEY not in "".join(traceback.format_exception(caught.value))
    assert KEY not in caplog.text


def tool_start(index: int, call_id: str) -> str:
    return sse(
        "content_block_start",
        index=index,
        content_block={
            "type": "tool_use",
            "id": call_id,
            "name": "lookup",
            "input": {},
        },
    )


def arguments(index: int, fragment: str) -> str:
    return sse(
        "content_block_delta",
        index=index,
        delta={
            "type": "input_json_delta",
            "partial_json": fragment,
        },
    )


TOOL_END = sse("message_delta", delta={"stop_reason": "tool_use"}) + sse("message_stop")


async def test_tool_arguments_are_isolated_per_block_and_request() -> None:
    tools = [{"name": "lookup", "input_schema": {"type": "object"}}]
    body = (
        sse("message_start", message={"usage": USAGE})
        + sse(
            "content_block_start", index=0, content_block={"type": "text", "text": ""}
        )
        + sse(
            "content_block_delta",
            index=0,
            delta={"type": "text_delta", "text": "Checking"},
        )
        + sse("content_block_stop", index=0)
        + tool_start(1, "a")
        + arguments(1, '{"query":"北')
        + arguments(1, '京"}')
        + sse("content_block_stop", index=1)
        + tool_start(2, "b")
        + arguments(2, "")
        + sse("content_block_stop", index=2)
        + TOOL_END
    )

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "tools" in payload:
            assert payload["tools"] == tools
            return httpx.Response(200, text=body)
        return httpx.Response(200, text=PARTIAL + sse("message_stop"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Client(http, BASE, KEY, "example")
        first = [frame async for frame in client.stream("system", MESSAGES, tools)]
        second = [frame async for frame in client.stream("system", MESSAGES)]
    assert first == [
        "Checking",
        Reply(
            [
                {"type": "text", "text": "Checking"},
                {
                    "type": "tool_use",
                    "id": "a",
                    "name": "lookup",
                    "input": {"query": "北京"},
                },
                {"type": "tool_use", "id": "b", "name": "lookup", "input": {}},
            ],
            "tool_use",
            USAGE,
        ),
    ]
    assert isinstance(second[-1], Reply)
    assert second[-1].content == [{"type": "text", "text": "你好"}]


@pytest.mark.parametrize(
    "tail",
    [
        arguments(0, '{"partial":') + sse("content_block_stop", index=0),
        arguments(0, "[]") + sse("content_block_stop", index=0),
        arguments(0, "{}"),
    ],
)
async def test_invalid_or_incomplete_tool_block_cannot_be_committed(tail: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=sse("message_start", message={})
            + tool_start(0, "a")
            + tail
            + TOOL_END,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = Client(http, BASE, KEY, "example")
        with pytest.raises(ModelError):
            _ = [frame async for frame in client.stream("system", MESSAGES)]


@pytest.mark.parametrize(
    "scenario", ["text", "broken_tool", "retry", "400", "429", "500"]
)
async def test_agent_handles_limits_and_provider_errors(
    tmp_path: Path, scenario: str
) -> None:
    from dqx.harness.agent import ChatAgent
    from dqx.runtime.runtime import Runtime
    from dqx.runtime.store import SQLiteStore
    from tests.test_runtime import Clock, until_done

    limits: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        limits.append(json.loads(request.content)["max_tokens"])
        if scenario.isnumeric():
            return httpx.Response(
                int(scenario),
                json={
                    "error": {"type": "bad_shape", "message": "invalid field " + KEY},
                    "request": "private body",
                    "usage": {"input_tokens": 111, "output_tokens": 1},
                },
            )
        if scenario == "text" or (scenario == "retry" and len(limits) == 2):
            body = PARTIAL.replace(
                "end_turn", "max_tokens" if scenario == "text" else "end_turn"
            )
        else:
            body = (
                tool_start(0, "lookup")
                + arguments(0, '{"arg":')
                + sse("content_block_stop", index=0)
                + sse(
                    "message_delta",
                    delta={"stop_reason": "max_tokens"},
                    usage={"output_tokens": 15},
                )
            )
        return httpx.Response(200, text=body + sse("message_stop"))

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http,
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(Client(http, BASE, KEY, "test", 15))) as rt,
    ):
        await rt.submit("s", "t", "new", "go")
        events = await until_done(rt)
    assert not any(e.type == "tool.requested" for e in events)
    assert KEY not in str(events) and "private body" not in str(events)
    if scenario.isnumeric():
        assert limits == [15] * (1 if scenario == "400" else 3)
        assert events[-1].type == "turn.failed"
        assert "bad_shape invalid field" in events[-1].data["error"]["message"]
        calls = [e.data for e in events if e.type == "model.called"]
        assert len(calls) == len(limits) and all(
            c["cost_usd"] > 0 and c["input_tokens"] == 111 for c in calls
        )
    elif scenario == "text":
        assert "截断" in str(events) and events[-1].type == "turn.succeeded"
    else:
        assert limits == [15, 30]
        if scenario == "broken_tool":
            assert events[-1].data["error"]["code"] == "tool_truncated"
        else:
            assert events[-1].type == "turn.succeeded"


@pytest.mark.parametrize("cut", [1, 5, 9])
async def test_raw_provider_calls_never_escape_a_split_stream(cut: int) -> None:
    tag = '<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="watch_list">'
    body = PARTIAL.replace("你", "稍等" + tag[:cut]).replace(
        "好", tag[cut:].replace('"', '\\"')
    ) + sse("message_stop")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))
    ) as http:
        seen = []
        with pytest.raises(ModelError) as caught:
            async for part in Client(http, BASE, KEY, "example").stream(
                "system", MESSAGES
            ):
                seen.append(part)
        assert seen == ["稍等"]
        assert caught.value.code == "model_protocol"
        assert caught.value.usage["output_tokens"] == 2


async def test_normal_comparison_can_end_a_text_delta() -> None:
    body = PARTIAL.replace("你", "a <").replace("好", " b") + sse("message_stop")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))
    ) as http:
        frames = [
            frame
            async for frame in Client(http, BASE, KEY, "example").stream(
                "system", MESSAGES
            )
        ]
        assert "".join(frame for frame in frames if isinstance(frame, str)) == "a < b"
        assert (
            isinstance(frames[-1], Reply) and frames[-1].content[0]["text"] == "a < b"
        )


THINKING = sse(
    "content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}
)


def text_at(index: int, text: str) -> str:
    return (
        sse(
            "content_block_start",
            index=index,
            content_block={"type": "text", "text": ""},
        )
        + sse(
            "content_block_delta",
            index=index,
            delta={"type": "text_delta", "text": text},
        )
        + sse("content_block_stop", index=index)
    )


def answer(body: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))
    )


@pytest.mark.parametrize(
    "rest, content, stop",
    [
        (
            text_at(1, "好的"),
            [{"type": "text", "text": "好的"}],
            "end_turn",
        ),
        (
            tool_start(1, "a")
            + arguments(1, "{}")
            + sse("content_block_stop", index=1),
            [{"type": "tool_use", "id": "a", "name": "lookup", "input": {}}],
            "tool_use",
        ),
    ],
)
@pytest.mark.parametrize("text", ["", "先想想"])
async def test_thinking_that_opens_a_reply_is_dropped(
    rest: str, content: list[dict[str, object]], stop: str, text: str
) -> None:
    body = (
        sse("message_start", message={"usage": USAGE})
        + THINKING
        + thought(text)
        + sse(
            "content_block_delta",
            index=0,
            delta={"type": "signature_delta", "signature": "sig"},
        )
        + sse("content_block_stop", index=0)
        + rest
        + sse("message_delta", delta={"stop_reason": stop})
        + sse("message_stop")
    )
    async with answer(body) as http:
        frames = [
            frame
            async for frame in Client(http, BASE, KEY, "example").stream(
                "system", MESSAGES
            )
        ]
    assert frames[-1] == Reply(content, stop, USAGE)
    assert text == "" or text not in str(frames)


def thought(text: str) -> str:
    return sse(
        "content_block_delta",
        index=0,
        delta={"type": "thinking_delta", "thinking": text},
    )


@pytest.mark.parametrize("text", ["", "先想想"])
async def test_a_reply_of_only_thinking_fails(text: str) -> None:
    body = (
        sse("message_start", message={"usage": USAGE})
        + THINKING
        + thought(text)
        + sse("content_block_stop", index=0)
        + sse("message_delta", delta={"stop_reason": "end_turn"})
        + sse("message_stop")
    )
    async with answer(body) as http:
        with pytest.raises(ModelError):
            _ = [
                frame
                async for frame in Client(http, BASE, KEY, "example").stream(
                    "system", MESSAGES
                )
            ]
