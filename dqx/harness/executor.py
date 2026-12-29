import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from dqx.hands.workspace import write
from dqx.runtime.types import (
    Deferred,
    Executor,
    Replay,
    ToolCall,
    ToolOutcome,
    ToolWrite,
    Turn,
)

from .tracing import tool_span


class ToolExecutor:
    def __init__(self, tools: Executor, workspace: Path, *, limit: int = 8192) -> None:
        self.tools = tools
        self.workspace = workspace
        self.limit = limit

    def replay(self, name: str) -> Replay:
        return self.tools.replay(name)

    async def start(self, call: ToolCall) -> ToolOutcome:
        with tool_span(call):
            return await self._preview(call, await self.tools.start(call))

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        with tool_span(call):
            result = await self.tools.query(call)
            return await self._preview(call, result) if result is not None else None

    async def _preview(self, call: ToolCall, result: ToolOutcome) -> ToolOutcome:
        if len(result.content) <= self.limit or call.name in (
            "read_file",
            "read_material",
            "browser_screenshot",
            "cloud_desktop",
        ):
            return result
        preview = result.content[: min(1024, self.limit)]
        if call.name == "recall":
            # A file reread has no link to the lifetime of its source records.
            return ToolOutcome(
                f"{preview}\n[Memory preview truncated. Narrow the recall query.]",
                result.is_error,
            )
        path = f"outputs/{call.execution_id}.txt"
        try:
            await asyncio.to_thread(write, self.workspace, path, result.content)
        except (OSError, ValueError) as exc:
            # Losing the full output does not undo a tool's side effect.
            note = f"Cannot save full output ({type(exc).__name__})"
        else:
            note = f"Full output ({len(result.content)} characters) in {path}. Use read_file."
            if call.name.startswith("browser_"):
                # A page is in reading order. Fill the existing allowance and
                # give a lossless continuation offset.
                end = max(0, self.limit - len(note) - 110)
                preview = result.content[:end]
                note += (
                    f" Preview. Continue at offset {end}. "
                    "textTruncated=true means even the file lacks the tail."
                )
        content = f"{preview}\n[{note}]"
        if isinstance(result, ToolWrite):
            # Preview the public result without discarding the event that
            # records the external action in the same transaction.
            def record(db: sqlite3.Connection, turn: Turn) -> ToolOutcome:
                actual = result.write(db, turn)
                if isinstance(actual, Deferred) or actual.content != result.content:
                    return actual
                return replace(actual, content=content)

            return replace(result, content=content, write=record)
        return replace(result, content=content)


class Provider(Executor, Protocol):
    @property
    def definitions(self) -> list[dict[str, Any]]: ...


class Registry:
    def __init__(self, *sources: Provider) -> None:
        self.sources = sources
        if len(self.definitions) != len(self.providers):
            raise ValueError("Duplicate tool name")

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return [d for src in self.sources for d in src.definitions]

    @property
    def providers(self) -> dict[str, Provider]:
        return {d["name"]: src for src in self.sources for d in src.definitions}

    def replay(self, name: str) -> Replay:
        provider = self.providers.get(name)
        return provider.replay(name) if provider else Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        provider = self.providers.get(call.name)
        return (
            await provider.start(call)
            if provider
            else ToolOutcome("Unknown tool", True)
        )

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        provider = self.providers.get(call.name)
        return await provider.query(call) if provider else None
