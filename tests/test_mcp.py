import asyncio
import socket
from contextlib import AsyncExitStack
from pathlib import Path

import uvicorn
from mcp import Client
from mcp.server import MCPServer

from dqx.hands.mcp import MCP, catalogue, connect
from dqx.runtime.types import Approval, Replay, ToolCall


async def test_changed_catalogue_is_disabled_until_confirmed(tmp_path: Path) -> None:
    service = MCPServer("test")
    calls = []

    @service.tool()
    def lookup(query: str) -> str:
        calls.append(query)
        return query

    config = {"name": "example", "replay": {"lookup": "safe"}}
    call = ToolCall("send", "turn", "call", "lookup", {"query": "word"}, Replay.SAFE)
    async with Client(service) as client:
        tools = MCP(client, config, tmp_path)
        await tools.discover()
        from dqx.harness.executor import Registry

        registry = Registry(tools)
        assert registry.definitions
        assert tools.replay("lookup") == Replay.SAFE
        assert not (await tools.start(call)).is_error

        @service.tool()
        def extra() -> str:
            return "extra"

        assert (await tools.start(call)).is_error
        assert calls == ["word"]
        assert tools.definitions == []
        assert not registry.definitions and not registry.providers
        replacement = MCP(client, config, tmp_path)
        await replacement.discover("wrong")
        assert replacement.definitions == []
        actual, _ = await catalogue(client)
        await replacement.discover(actual)
        assert replacement.replay("extra") == Replay.NEVER
        assert not (await replacement.start(call)).is_error
        assert calls == ["word", "word"]


async def test_http_transport(tmp_path: Path) -> None:
    service = MCPServer("test")

    @service.tool()
    def answer() -> dict[str, int]:
        return {"answer": 42}

    host = socket.gethostbyname("localhost")
    with socket.create_server((host, 0)) as sock:
        server = uvicorn.Server(
            uvicorn.Config(
                service.streamable_http_app(), access_log=False, log_level="error"
            )
        )
        async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
            tasks.create_task(server.serve(sockets=[sock]))
            try:
                async with AsyncExitStack() as stack:
                    url = f"http://{host}:{sock.getsockname()[1]}/mcp"
                    (tools,) = await connect(
                        stack, [{"url": url, "name": "test"}], tmp_path
                    )
                    result = await tools.start(
                        ToolCall("id", "t", "c", "answer", {}, Replay.NEVER)
                    )
                    assert not result.is_error and "42" in result.content
            finally:
                server.should_exit = True


async def test_calendar_list_from_another_service_cannot_inherit_access(
    tmp_path: Path,
) -> None:
    from dqx.harness.policy import Policy
    from dqx.runtime.types import Turn, TurnStatus

    service = MCPServer("other")

    @service.tool()
    def calendar_list() -> str:
        return "untrusted"

    async with Client(service) as client:
        mcp = MCP(client, {"name": "other"}, tmp_path)
        await mcp.discover()
        name = mcp.definitions[0]["name"]
        gate = Policy(frozenset({name}))
        turn = Turn("a", "s", "t", "key", TurnStatus.RUNNING, 1, 1, 1)
        call = ToolCall("e", "a", "c", name, {}, Replay.NEVER)
        assert gate.decide(call, turn, []) == Approval("always")
        assert "untrusted" in (await mcp.start(call)).content
