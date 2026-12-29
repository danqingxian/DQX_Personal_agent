"""Serve only task-supplied pages. A model-provided URL is never a connection target."""

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address
from typing import Any

import httpx

from dqx.runtime.types import Replay, ToolCall, ToolOutcome


class Pages:
    def __init__(
        self,
        http: httpx.AsyncClient,
        paths: dict[str, str],
        requests: list[dict[str, Any]],
    ) -> None:
        self.http = http
        self.paths = paths
        self.requests = requests
        self.definitions: list[dict[str, Any]] = [
            {
                "name": "fetch_url",
                "description": "Read a public HTTP(S) text page.",
                "input_schema": {
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                    "additionalProperties": False,
                },
            }
        ]

    def replay(self, name: str) -> Replay:
        return Replay.SAFE

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        url = call.arguments.get("url")
        if not isinstance(url, str) or url not in self.paths:
            return ToolOutcome("Page unavailable", True)
        response = await self.http.get(self.paths[url])
        response.raise_for_status()
        self.requests.append({"url": url, "method": "GET"})
        return ToolOutcome(response.text)


@asynccontextmanager
async def website(
    pages: dict[str, str], requests: list[dict[str, Any]]
) -> AsyncIterator[Pages]:
    paths = {url: f"/{index}" for index, url in enumerate(pages)}
    routes = {f"GET {path} HTTP/1.1".encode(): url for url, path in paths.items()}

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(5):
                headers = await reader.readuntil(b"\r\n\r\n")
                url = routes.get(headers.split(b"\r\n", 1)[0])
                status = b"404 Not Found" if url is None else b"200 OK"
                writer.write(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nContent-Type: text/html; charset=utf-8\r\nConnection: close\r\n\r\n"
                )
                if url is not None:
                    writer.write(pages[url].encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    host = str(IPv4Address(socket.INADDR_LOOPBACK))
    async with await asyncio.start_server(serve, host, 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://{host}:{port}", trust_env=False
        ) as http:
            yield Pages(http, paths, requests)
