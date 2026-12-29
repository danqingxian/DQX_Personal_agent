"""The same Model, spoken over OpenAI's Responses API.

DQX keeps its messages in the Anthropic shape. This module translates them on
the way out and translates the stream back, so the harness never knows which
provider a bot uses.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from dqx.runtime.types import Block, Message

from .client import (
    ModelError,
    Reply,
    arguments,
    output_multiplier,
    provider_error,
    tokens,
)


def is_openai(model: str) -> bool:
    return model.startswith("gpt-")


class Responses:
    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int = 4096,
        effort: str = "low",
    ) -> None:
        if max_tokens < 1:
            raise ValueError("Invalid DQX_MAX_TOKENS")
        self.http = http
        self.url = base_url.rstrip("/") + "/responses"
        self.key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        body: dict[str, Any] = {
            "model": self.model,
            "input": translate(messages),
            "stream": True,
            "store": False,
            "reasoning": {"effort": self.effort},
            # Reasoning tokens count against this cap, so leave them room.
            "max_output_tokens": self.max_tokens * output_multiplier.get() * 2,
        }
        if system:
            body["instructions"] = system
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t["input_schema"],
                    "strict": False,
                }
                for t in tools
            ]
        usage: dict[str, int] = {}
        headers = {"authorization": f"Bearer {self.key}"}
        try:
            async with self.http.stream(
                "POST", self.url, headers=headers, json=body
            ) as response:
                if not response.is_success:
                    await response.aread()
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = {}
                    raise provider_error(response.status_code, payload, self.key, usage)
                async for part in _decode(response, usage, self.key):
                    yield part
        except ModelError as exc:
            exc.usage = tokens(usage)
            raise
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError(type(exc).__name__, usage=tokens(usage)) from None


def translate(messages: list[Message]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        parts: list[dict[str, Any]] = []
        for block in message["content"]:
            if block["type"] in {"tool_use", "tool_result"}:
                _flush(items, role, parts)
                items.append(_call(block))
            else:
                parts.append(_part(role, block))
        _flush(items, role, parts)
    return items


def _flush(items: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    if parts:
        items.append({"role": role, "content": parts.copy()})
        parts.clear()


def _part(role: str, block: Block) -> dict[str, Any]:
    match block["type"]:
        case "text":
            kind = "output_text" if role == "assistant" else "input_text"
            return {"type": kind, "text": block["text"]}
        case "image":
            return _image(block)
        case other:
            raise ModelError(f"Unsupported block {other}", retryable=False)


def _call(block: Block) -> dict[str, Any]:
    if block["type"] == "tool_use":
        return {
            "type": "function_call",
            "call_id": block["id"],
            "name": block["name"],
            "arguments": json.dumps(block["input"], ensure_ascii=False),
        }
    return {
        "type": "function_call_output",
        "call_id": block["tool_use_id"],
        "output": _output(block),
    }


def _image(block: Block) -> dict[str, Any]:
    source = block["source"]
    return {
        "type": "input_image",
        "image_url": f"data:{source['media_type']};base64,{source['data']}",
    }


def _output(block: Block) -> str | list[dict[str, Any]]:
    content = block["content"]
    prefix = "Error: " if block.get("is_error") else ""
    if isinstance(content, str):
        return prefix + content
    parts: list[dict[str, Any]] = []
    for part in content:
        if part["type"] == "image":
            parts.append(_image(part))
        else:
            parts.append({"type": "input_text", "text": prefix + part["text"]})
    return parts


async def _decode(
    response: httpx.Response, usage: dict[str, int], key: str
) -> AsyncIterator[str | Reply]:
    async for line in response.aiter_lines():
        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
            continue
        event = json.loads(line[5:])
        match event["type"]:
            case "response.output_text.delta" if event["delta"]:
                yield event["delta"]
            case "response.completed" | "response.incomplete":
                yield _reply(event["response"], usage)
                return
            case "response.failed" | "error":
                detail = event.get("response", {}).get("error") or event
                raise provider_error(200, {"error": detail}, key, usage)
    raise ModelError("Incomplete model reply")


def _reply(data: dict[str, Any], usage: dict[str, int]) -> Reply:
    counts = data.get("usage") or {}
    cached = (counts.get("input_tokens_details") or {}).get("cached_tokens", 0)
    # DQX counts fresh and cached input apart, as the Anthropic protocol does.
    usage.update(
        input_tokens=counts.get("input_tokens", 0) - cached,
        cache_read_input_tokens=cached,
        output_tokens=counts.get("output_tokens", 0),
    )
    content: list[Block] = []
    for item in data["output"]:
        match item["type"]:
            case "message":
                text = "".join(
                    p["text"] for p in item["content"] if p["type"] == "output_text"
                )
                if text:
                    content.append({"type": "text", "text": text})
            case "function_call":
                content.append(
                    {
                        "type": "tool_use",
                        "id": item["call_id"],
                        "name": item["name"],
                        "input": arguments(item["name"], item["arguments"] or "{}"),
                    }
                )
    if data["status"] == "incomplete":
        reason = (data.get("incomplete_details") or {}).get("reason")
        if reason != "max_output_tokens":
            raise ModelError(f"Model reply incomplete: {reason}", usage=tokens(usage))
        content = [b for b in content if b["type"] == "text"]
        stop = "max_tokens"
    else:
        stop = (
            "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        )
    if not content:
        content.append({"type": "text", "text": ""})
    return Reply(content, stop, tokens(usage))
