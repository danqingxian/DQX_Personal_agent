"""One meter for every arm, placed where the request leaves the process.

Each agent library retries and asks side questions of its own. Counting HTTP
requests to the model is the only number that means the same for all of them.
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx

type Data = dict[str, Any]

# Seconds to wait after each refusal of one request before giving up on it.
WAITS = (5, 10, 20, 40, 60, 60, 60)


def _usage(body: bytes) -> Data:
    """Model name and token counts from an Anthropic stream or an OpenAI reply.

    OpenAI counts cached tokens inside its prompt tokens and Anthropic beside
    its input tokens. Here `input` always includes `cached`.
    """
    text = body.decode("utf-8", "replace")
    lines = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    found: Data = {}
    model = None
    for chunk in lines or [text]:
        try:
            event = json.loads(chunk)
        except ValueError:
            continue
        for part in (event, event.get("message"), event.get("response")):
            if isinstance(part, dict):
                model = part.get("model") or model
                found |= part.get("usage") or {}
    if "prompt_tokens" in found:
        details = found.get("prompt_tokens_details") or {}
        tokens = {
            "input": found["prompt_tokens"],
            "cached": details.get("cached_tokens") or 0,
            "output": found.get("completion_tokens", 0),
        }
    else:
        read = found.get("cache_read_input_tokens")
        written = found.get("cache_creation_input_tokens") or 0
        tokens = {
            "input": (found.get("input_tokens") or 0) + (read or 0) + written,
            # This proxy's Anthropic route leaves it out. That is not a zero.
            "cached": read,
            "output": found.get("output_tokens") or 0,
        }
    return {"model": model, "raw_usage": found} | tokens


def _append(path: Path, row: Data) -> None:
    with path.open("a") as file:
        print(json.dumps(row), file=file)


class _Body(httpx.AsyncByteStream):
    def __init__(
        self, inner: httpx.AsyncByteStream, finish: Callable[[bytes], None]
    ) -> None:
        self.inner = inner
        self.finish = finish
        self.data = bytearray()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self.inner:
            self.data.extend(chunk)
            yield chunk

    async def aclose(self) -> None:
        await self.inner.aclose()
        self.finish(bytes(self.data))


class Meter(httpx.AsyncBaseTransport):
    """Writes a line to `calls.jsonl` for every request the model answered.

    Other work shares the proxy, which then refuses calls for a while. That says
    nothing about an arm, so refused requests wait here, unseen by the agent,
    and the time they took is kept apart in `paused` and added to `deadline`.
    """

    def __init__(self, folder: Path, limit: int, exhausted: BaseException) -> None:
        self.inner: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport()
        self.folder = folder
        self.limit = limit
        self.exhausted = exhausted
        self.count = 0
        self.paused = 0.0
        self.deadline: asyncio.Timeout | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.count >= self.limit:
            raise self.exhausted
        self.count += 1
        request.headers["accept-encoding"] = "identity"
        for wait in WAITS:
            started = time.monotonic()
            response = None
            try:
                response = await self.inner.handle_async_request(request)
                status = response.status_code
            except httpx.TransportError:
                status = 0
            # A malformed request is the arm's own doing, so it sees the 400.
            if response and status in (200, 400):
                return self._answered(request, response, started)
            if response:
                await response.aclose()
            await asyncio.sleep(wait)
            lost = time.monotonic() - started
            _append(self.folder / "refused.jsonl", {"status": status, "seconds": lost})
            self.paused += lost
            if self.deadline and (end := self.deadline.when()):
                self.deadline.reschedule(end + lost)
        _append(self.folder / "refused.jsonl", {"gave_up": True})
        raise self.exhausted

    def _answered(
        self, request: httpx.Request, response: httpx.Response, started: float
    ) -> httpx.Response:
        # Now, not when the reply ends: a killed run has still spent the call.
        _append(
            Path(os.environ["INFINITY_LEDGER"]),
            {"run": self.folder.name, "at": time.time()},
        )
        row = {
            "number": self.count,
            "status": response.status_code,
            "request_bytes": len(request.content),
        }

        def record(body: bytes) -> None:
            seconds = time.monotonic() - started
            _append(
                self.folder / "calls.jsonl", row | {"seconds": seconds} | _usage(body)
            )

        assert isinstance(response.stream, httpx.AsyncByteStream)
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_Body(response.stream, record),
            extensions=response.extensions,
        )
