"""One model client for every arm: same request, same limits, one log per run."""

import asyncio
import json
import os
import re
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from dqx.model.client import Client, Model, ModelError, Reply, output_multiplier
from dqx.runtime.types import Message

_NAME = re.compile(rb'"model"\s*:\s*"([^"]+)"')
_RETRY_AFTER = (2, 10, 30, 60)


class _Named(httpx.AsyncByteStream):
    """Read the served model's name off the stream. DQX's client does not keep it."""

    def __init__(self, inner: httpx.AsyncByteStream, seen: list[str]) -> None:
        self.inner = inner
        self.seen = seen

    async def __aiter__(self) -> AsyncIterator[bytes]:
        named = False
        async for chunk in self.inner:
            if not named and (found := _NAME.search(chunk)):
                self.seen.append(found[1].decode())
                named = True
            yield chunk

    async def aclose(self) -> None:
        await self.inner.aclose()


def connect(model: str, seen: list[str]) -> tuple[httpx.AsyncClient, Client]:
    async def name(response: httpx.Response) -> None:
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = _Named(response.stream, seen)

    http = httpx.AsyncClient(
        timeout=300, trust_env=False, event_hooks={"response": [name]}
    )
    base = os.environ.get("PROXY_BASE_URL", "http://localhost:8317")
    return http, Client(http, base, os.environ["PROXY_API_KEY"], model)


class Metered:
    """Count steps, retry a failed request, and log each call where SIGKILL cannot lose it.

    The step limit counts one process's calls, so a restarted agent gets the same
    allowance whether it kept its history or lost it.
    """

    def __init__(
        self, inner: Model, log: Path, limit: int, seen: list[str], role: str = "agent"
    ) -> None:
        self.inner = inner
        self.model = getattr(inner, "model", "")
        self.log = log
        self.limit = limit
        self.seen = seen
        self.role = role
        self.steps = 0

    def _write(self, entry: dict[str, Any]) -> None:
        with self.log.open("a") as sink:
            print(json.dumps(entry), file=sink, flush=True)

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if self.steps >= self.limit:
            raise ModelError("Step limit", retryable=False, code="step_limit")
        self.steps += 1
        for pause in (*_RETRY_AFTER, None):
            started = time.time()
            entry = {"t": started, "role": self.role}
            try:
                reply = await self._one(system, messages, tools)
            except ModelError as exc:
                spent = {"s": time.time() - started, **exc.usage}
                self._write(entry | spent | {"error": f"{exc.code}: {exc}"[:200]})
                if exc.code != "model_request" or not exc.retryable:
                    raise
                if pause is None:
                    raise ModelError(str(exc), retryable=False, code="infra") from exc
                await asyncio.sleep(pause)
                continue
            self._write(
                entry
                | {
                    "s": time.time() - started,
                    "model": self.seen[-1] if self.seen else self.model,
                    "stop": reply.stop_reason,
                    "content": reply.content,
                    **reply.usage,
                }
            )
            yield reply
            return

    async def _one(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
    ) -> Reply:
        async for part in self.inner.stream(system, messages, tools):
            if isinstance(part, Reply):
                return part
        raise ModelError("Missing final reply")


async def ask(
    model: Model, system: str, messages: list[Message], tools: list[dict[str, Any]]
) -> Reply:
    """One usable reply, with the second chances DQX's own loop gives (ChatAgent._answer)."""
    for attempt in range(4):
        try:
            reply = await _reply(model, system, messages, tools)
            if not _cut(reply):
                return reply
            token = output_multiplier.set(2)
            try:
                reply = await _reply(model, system, messages, tools)
            finally:
                output_multiplier.reset(token)
            if _cut(reply):
                raise ModelError(
                    "Tool arguments truncated twice",
                    retryable=False,
                    code="tool_truncated",
                )
            return reply
        except ModelError as exc:
            if exc.code != "model_protocol" or attempt == 3:
                raise
    raise AssertionError("unreachable")


async def _reply(
    model: Model, system: str, messages: list[Message], tools: list[dict[str, Any]]
) -> Reply:
    # DQX sorts its tools by name. Send every arm's in that order.
    ordered = sorted(tools, key=lambda tool: tool["name"])
    async for part in model.stream(system, messages, ordered):
        if isinstance(part, Reply):
            return part
    raise ModelError("Missing final reply")


def _cut(reply: Reply) -> bool:
    return reply.stop_reason == "max_tokens" and any(
        block["type"] == "tool_use" for block in reply.content
    )
