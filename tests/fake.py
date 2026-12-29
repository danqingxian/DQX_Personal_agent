import json
from collections.abc import AsyncIterator
from typing import Any

from dqx.harness.compact import _CHECKPOINT
from dqx.model.client import Reply
from dqx.runtime.types import Message


class FakeModel:
    model = "script"

    def __init__(self, *replies: str | Reply | Exception) -> None:
        self.replies = iter(replies)
        self.calls: list[list[Message]] = []

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.calls.append(messages)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            reply = Reply([{"type": "text", "text": reply}], "end_turn", {})
        for block in reply.content:
            if block["type"] == "text":
                for char in block["text"]:
                    yield char
        yield reply


def checkpoint(goal: str) -> str:
    """A compaction checkpoint that passes validation, with only a goal."""
    state = {"goal": goal, "open": [], "decided": [], "facts": [], "done": []}
    return json.dumps(state, ensure_ascii=False)


class Checkpoints(FakeModel):
    """Writes a valid checkpoint for every compaction; the script answers the rest."""

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if system == _CHECKPOINT:
            self.calls.append(messages)
            text = checkpoint("earlier conversation")
            yield Reply([{"type": "text", "text": text}], "end_turn", {})
            return
        async for part in super().stream(system, messages, tools):
            yield part
