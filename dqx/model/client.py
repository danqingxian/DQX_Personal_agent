import json
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from dqx.runtime.types import Block, Message

output_multiplier: ContextVar[int] = ContextVar("output_multiplier", default=1)


class ModelError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        usage: dict[str, int] | None = None,
        code: str = "model_request",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.usage = usage or {}
        self.code = code


def provider_error(
    status: int, payload: object, key: str, usage: dict[str, int]
) -> ModelError:
    detail = payload.get("error", {}) if isinstance(payload, dict) else {}
    if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
        usage.update(payload["usage"])
    label = f"Model HTTP {status}" if status != 200 else "Model stream failed"
    if isinstance(detail, dict):
        for field in ("type", "message"):
            value = detail.get(field)
            if isinstance(value, str):
                value = value.replace(key, "[redacted]") if key else value
                # Only take diagnostic text, never payloads echoed as structured JSON.
                label += " " + value.split("{", 1)[0].split("[", 1)[0].strip()[:320]
    return ModelError(
        label.strip(),
        retryable=not 400 <= status < 500 or status == 429,
        usage=tokens(usage),
    )


def arguments(name: str, raw: str) -> dict[str, Any]:
    """A tool call's arguments, or a protocol error the harness hands back to the model.

    The message names the tool but never echoes the arguments, which may hold
    whatever the model was about to send.
    """
    try:
        value = json.loads(raw)
    except ValueError:
        raise ModelError(
            f"Tool {name} arguments are not valid JSON", code="model_protocol"
        ) from None
    if not isinstance(value, dict):
        raise ModelError(
            f"Tool {name} arguments must be a JSON object", code="model_protocol"
        )
    return value


def tokens(usage: dict[str, Any]) -> dict[str, int]:
    return {
        k: v
        for k, v in usage.items()
        if k.endswith("_tokens") and type(v) is int and v >= 0
    }


@dataclass(frozen=True)
class Reply:
    content: list[Block]
    stop_reason: str
    usage: dict[str, int]


class Model(Protocol):
    def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]: ...


class Client:
    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int = 4096,
    ) -> None:
        if max_tokens < 1:
            raise ValueError("Invalid DQX_MAX_TOKENS")
        self.max_tokens = max_tokens
        self.http = http
        self.url = base_url.rstrip("/") + "/v1/messages"
        self.headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        self.model = model

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        body = {
            "model": self.model,
            "system": system,
            "stream": True,
            "max_tokens": self.max_tokens * output_multiplier.get(),
            "thinking": {"type": "disabled"},
        }
        if tools:
            body["tools"] = tools
        body["messages"] = messages
        usage: dict[str, int] = {}
        try:
            async with self.http.stream(
                "POST", self.url, headers=self.headers, json=body
            ) as response:
                if not response.is_success:
                    await response.aread()
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = {}
                    raise provider_error(
                        response.status_code, payload, self.headers["x-api-key"], usage
                    )
                async for part in _decode(response, usage, self.headers["x-api-key"]):
                    yield part
        except ModelError as exc:
            exc.usage = tokens(usage)
            raise
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            # Transport exceptions can include headers or response data.
            raise ModelError(type(exc).__name__, usage=tokens(usage)) from None


# A provider can serialize an internal tool invocation as ordinary text.
# Do not display, commit or try to interpret that invocation as a tool call.
_CONTROL = "<｜｜DSML｜｜"


def _visible(text: str) -> tuple[str, str]:
    if _CONTROL in text:
        return text.split(_CONTROL, 1)[0], _CONTROL
    start = text.rfind("<", -len(_CONTROL))
    if start >= 0 and _CONTROL.startswith(text[start:]):
        return text[:start], text[start:]
    return text, ""


async def _decode(
    response: httpx.Response, usage: dict[str, int], key: str
) -> AsyncIterator[str | Reply]:
    content: list[Block] = []
    fragments: dict[int, list[str]] = {}
    raw: dict[int, str] = {}
    stop = None
    held = ""
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        event = json.loads(line[5:])
        match event["type"]:
            case "message_start":
                usage.update(event["message"].get("usage", {}))
            case "content_block_start":
                block = event["content_block"]
                index = event["index"]
                # Thinking is off in every request, yet some relays still send it.
                # Hold its slot and drop it at the end: nobody asked for it, and
                # failing the reply only gets the same one again on every retry.
                if index != len(content) or block["type"] not in {
                    "text",
                    "tool_use",
                    "thinking",
                }:
                    raise ModelError("Invalid content block")
                if block["type"] == "text":
                    _, held = _visible(held + block["text"])
                content.append(block)
                fragments[index] = []
            case "content_block_delta":
                index, delta = event["index"], event["delta"]
                match content[index]["type"], delta["type"]:
                    case "text", "text_delta":
                        fragments[index].append(delta["text"])
                        visible, held = _visible(held + delta["text"])
                        if visible:
                            yield visible
                    case "tool_use", "input_json_delta":
                        fragments[index].append(delta["partial_json"])
                    case "thinking", "thinking_delta" | "signature_delta":
                        pass
                    case _:
                        raise ModelError("Invalid content delta")
            case "content_block_stop":
                index = event["index"]
                block = content[index]
                value = "".join(fragments.pop(index))
                if block["type"] == "text":
                    block["text"] += value
                elif block["type"] == "tool_use":
                    raw[index] = value
            case "message_delta":
                usage.update(event.get("usage", {}))
                stop = event["delta"].get("stop_reason")
            case "message_stop" if (
                stop
                and any(block["type"] != "thinking" for block in content)
                and (not fragments or stop == "max_tokens")
            ):
                # Consume the stream through the final usage report even when
                # the provider sent a malformed control tag across SSE frames.
                if held == _CONTROL:
                    raise ModelError(
                        "模型返回了无效的工具指令。本次回复未执行，请重试。",
                        code="model_protocol",
                    )
                if held:
                    yield held
                if stop != "max_tokens":
                    for index, value in raw.items():
                        block = content[index]
                        block["input"] = arguments(
                            block["name"], value or json.dumps(block["input"])
                        )
                else:
                    for index, parts in fragments.items():
                        if content[index]["type"] == "text":
                            content[index]["text"] += "".join(parts)
                kept = [block for block in content if block["type"] != "thinking"]
                yield Reply(kept, stop, tokens(usage))
                return
            case "error":
                raise provider_error(200, event, key, usage)
    raise ModelError("Incomplete model reply")


def model_name(model: Model) -> str:
    name = getattr(model, "model", None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Missing model name")
    return name
