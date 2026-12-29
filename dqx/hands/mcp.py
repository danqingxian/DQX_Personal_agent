"""Expose a server only while its advertised tools match the owner's pin."""

import asyncio
import hashlib
import json
import logging
import re
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.types import Tool

from dqx.runtime.crash import crashpoint
from dqx.runtime.types import Replay, ToolCall, ToolOutcome


async def catalogue(client: Client) -> tuple[str, list[Tool]]:
    tools = []
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor, cache_mode="bypass")
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            break
    tools.sort(key=lambda t: t.name)
    encoded = json.dumps(
        [tool.model_dump(mode="json", exclude_none=True) for tool in tools],
        sort_keys=True,
    )
    return hashlib.sha256(encoded.encode()).hexdigest(), tools


def _pin(path: Path, value: str, confirmed: str | None) -> bool:
    path.parent.mkdir(exist_ok=True, parents=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(value)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != value:
            if confirmed != value:
                return False
            temporary = path.with_suffix(".new")
            temporary.write_text(value, encoding="utf-8")
            temporary.replace(path)
    return True


def public_name(server: str, name: str) -> str:
    # Reserve short names for explicitly paired services. A custom MCP
    # cannot impersonate another server or a local tool through its schema.
    if (
        server == "calendar"
        and name
        in {"calendar_list", "calendar_create", "calendar_update", "calendar_delete"}
    ) or (
        server == "mail"
        and name
        in {"mail_search", "mail_read", "mail_changes", "mail_send", "mail_save_draft"}
    ):
        return name
    return f"mcp_{len(server)}_{server}_{name}"


class MCP:
    def __init__(self, client: Client, config: dict[str, Any], pins: Path) -> None:
        self.client = client
        self.name = config["name"]
        if not re.fullmatch("[a-zA-Z0-9_-]+", self.name):
            raise ValueError("Invalid server name")
        self.path = pins / self.name
        self.replays = {
            name: Replay(value) for name, value in config.get("replay", {}).items()
        }
        self.queries = config.get("queries", {})
        self.definitions: list[dict[str, Any]] = []
        self.digest = ""
        self.remote: dict[str, str] = {}

    def disable(self, actual: str) -> None:
        logging.getLogger(__name__).warning(
            "MCP %s disabled. Review tool hash %s", self.name, actual
        )
        self.digest = ""
        self.definitions.clear()
        self.remote.clear()

    async def discover(self, confirmed: str | None = None) -> None:
        actual, tools = await catalogue(self.client)
        if not await asyncio.to_thread(_pin, self.path, actual, confirmed):
            self.disable(actual)
            return
        self.digest = actual
        self.remote = {public_name(self.name, t.name): t.name for t in tools}
        self.definitions = [
            {
                "name": public_name(self.name, tool.name),
                "description": tool.description or tool.name,
                "input_schema": tool.input_schema,
            }
            for tool in tools
        ]

    def replay(self, name: str) -> Replay:
        return self.replays.get(self.remote.get(name, name), Replay.NEVER)

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        if name := self.queries.get(self.remote.get(call.name, call.name)):
            return await self.invoke(
                name, {"execution_id": call.execution_id}, call.execution_id
            )
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        result = await self.invoke(
            self.remote.get(call.name, call.name), call.arguments, call.execution_id
        )
        return result or ToolOutcome("Server disabled pending tool review", True)

    async def invoke(
        self, name: str, args: dict[str, Any], execution_id: str
    ) -> ToolOutcome | None:
        if not self.digest:
            return None
        actual, tools = await catalogue(self.client)
        if actual != self.digest or name not in {tool.name for tool in tools}:
            self.disable(actual)
            return None
        result = await self.client.call_tool(
            name, args, meta={"execution_id": execution_id}
        )
        crashpoint("tool.executing")
        if result.structured_content is not None:
            text = json.dumps(result.structured_content, ensure_ascii=False)
        else:
            text = "\n".join(
                item.text for item in result.content if item.type == "text"
            )
        return ToolOutcome(text, result.is_error)


async def connect(
    stack: AsyncExitStack, configs: list[dict[str, Any]], pins: Path
) -> list[MCP]:
    servers = []
    for config in configs:
        if "url" in config:
            target = config["url"]
        else:
            target = StdioServerParameters(
                command=config.get("command", sys.executable), args=config["args"]
            )
        client = await stack.enter_async_context(
            Client(target, read_timeout_seconds=30)
        )
        server = MCP(client, config, pins)
        await server.discover(config.get("confirm"))
        servers.append(server)
    return servers
