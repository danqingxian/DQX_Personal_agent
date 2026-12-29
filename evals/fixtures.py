"""An independent mailbox, calendar and loopback site per evaluation trial."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mcp import Client

from dqx.hands.mcp import MCP
from dqx.harness.executor import Provider
from dqx.runtime.types import ToolCall, ToolOutcome
from mcp_servers import calendar, mail
from mcp_servers.store import Store

from .web_fixture import website

type State = dict[str, list[dict[str, Any]]]


@dataclass
class World:
    directory: Path
    pages: dict[str, str] = field(default_factory=dict)
    providers: list[Provider] = field(default_factory=list)
    state: State = field(default_factory=dict)

    async def snapshot(self) -> State:
        def read() -> State:
            mailbox = Store(self.directory / "mail.json").read()
            schedule = Store(self.directory / "calendar.json").read()
            return {
                "inbox": mailbox.get("inbox", []),
                "outbox": mailbox.get("outbox", []),
                "drafts": mailbox.get("drafts", []),
                "calendar": schedule.get("events", []),
            }

        self.state.update(await asyncio.to_thread(read))
        return {key: values.copy() for key, values in self.state.items()}


class RecordedMCP(MCP):
    def __init__(
        self, client: Client, name: str, reads: tuple[str, ...], world: World
    ) -> None:
        replay = {tool: "safe" for tool in reads}
        super().__init__(
            client, {"name": name, "replay": replay}, world.directory / "pins"
        )
        self.state = world.state

    async def start(self, call: ToolCall) -> ToolOutcome:
        result = await super().start(call)
        if not result.is_error:
            if call.name in self.replays:
                self.state[call.name].append(
                    {**call.arguments, **json.loads(result.content)}
                )
            elif self.name == "calendar":
                self.state["calendar_write"].append(
                    {
                        **json.loads(result.content),
                        "operation": call.name.removeprefix("calendar_"),
                    }
                )
        return result


@asynccontextmanager
async def fixtures(
    task: dict[str, Any], root: Path, *, persistent: bool = False
) -> AsyncIterator[World]:
    setup = task.get("fixtures", {})
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    # Close MCP normally so its task groups won't wrap evaluator errors in ExceptionGroup.
    async with aclosing(AsyncExitStack()) as stack:
        folder = (
            str(root)
            if persistent
            else stack.enter_context(TemporaryDirectory(dir=root))
        )
        world = World(Path(folder), pages=dict(setup.get("pages", {})))
        mailbox = dict(setup.get("mail", {}))
        clock = datetime.fromisoformat(
            str(setup.get("clock", "2026-01-01T00:00+00:00"))
        )

        def seed() -> None:
            for name, data in (
                ("mail", mailbox),
                ("calendar", setup.get("calendar", {})),
            ):
                path = world.directory / f"{name}.json"
                if persistent and path.exists():
                    continue
                path.write_text(
                    json.dumps(data, default=lambda value: value.isoformat())
                )

        await asyncio.to_thread(seed)
        for name, server, reads in (
            (
                "mail",
                mail.server(world.directory, lambda: clock),
                ("mail_search", "mail_read", "mail_changes"),
            ),
            ("calendar", calendar.server(world.directory), ("calendar_list",)),
        ):
            client = await stack.enter_async_context(
                Client(server, read_timeout_seconds=5)
            )
            provider = RecordedMCP(client, name, reads, world)
            await provider.discover()
            world.providers.append(provider)
            for tool in reads:
                world.state[tool] = []
        world.state["calendar_write"] = []
        world.state["web_request"] = []
        world.providers.append(
            await stack.enter_async_context(
                website(world.pages, world.state["web_request"])
            )
        )
        yield world
