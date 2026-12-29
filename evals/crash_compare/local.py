import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dqx.model.client import Reply
from dqx.runtime.types import Message, Replay, ToolCall, ToolOutcome
from evals.tool_crash import Script, drive


@dataclass
class Mail:
    directory: Path
    point: str
    resume: bool

    def replay(self, name: str) -> Replay:
        return Replay.NEVER

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        raise AssertionError("Mail has no status API")

    async def start(self, call: ToolCall) -> ToolOutcome:
        from .worker import send

        send(self.directory, self.point, self.resume)
        return ToolOutcome("sent")


def run(directory: Path, point: str, resume: bool) -> None:
    from .worker import hit

    class Model(Script):
        async def stream(
            self,
            system: str,
            messages: list[Message],
            tools: list[dict[str, Any]] | None = None,
        ) -> AsyncIterator[str | Reply]:
            async for part in super().stream(system, messages, tools):
                if isinstance(part, Reply) and self.final.is_set():
                    hit(directory, point, resume, "model:after")
                yield part

    def check_inbox() -> bool:
        return bool((directory / "deliveries").read_text())

    events = asyncio.run(
        drive(
            directory,
            131 if resume else 100,
            "never",
            Mail(directory, point, resume),
            check_inbox,
            Model("never"),
        )
    )
    assert any(e.type == "tool.unknown" for e in events) == point.startswith("tool:")
