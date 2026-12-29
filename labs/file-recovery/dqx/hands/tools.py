import asyncio
import json
import socket
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from html.parser import HTMLParser
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from dqx.runtime.crash import crashpoint
from dqx.runtime.threads import before_cleanup
from dqx.runtime.types import Replay, ToolCall, ToolOutcome, ToolWrite, Turn

from .mail import SMTP
from .workspace import PAGE_SIZE, matches, read, staged

_TOOLS = {
    "send_email": (
        Replay.NEVER,
        "Send an email to one recipient.",
        ["to", "subject", "body"],
    ),
    "fetch_url": (
        Replay.SAFE,
        "Read public HTTP(S) text, HTML, JSON or XML. Use browser_open for JavaScript-rendered pages.",
        ["url"],
    ),
    "read_file": (
        Replay.SAFE,
        f"Read up to {PAGE_SIZE} UTF-8 workspace file characters from an optional zero-based character offset.",
        ["path"],
    ),
    "write_file": (
        Replay.QUERY,
        "Replace a UTF-8 file in the workspace.",
        ["path", "content"],
    ),
}
_MAX_BYTES = 4 * 1024 * 1024
_MAX_TEXT = 48_000


class Tools:
    def __init__(
        self, http: httpx.AsyncClient, workspace: Path, smtp: SMTP | None = None
    ) -> None:
        self.http = http
        self.workspace = workspace
        self.smtp = smtp
        self.definitions: list[dict[str, Any]] = [
            {
                "name": name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": {key: {"type": "string"} for key in keys},
                    "required": keys,
                    "additionalProperties": False,
                },
            }
            for name, (_, description, keys) in _TOOLS.items()
            if name != "send_email" or smtp is not None
        ]
        for tool in self.definitions:
            if tool["name"] == "read_file":
                tool["input_schema"]["properties"]["offset"] = {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                }

    def replay(self, name: str) -> Replay:
        return _TOOLS[name][0] if name in _TOOLS else Replay.NEVER

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        if call.name != "write_file" or call.arguments.keys() != {"path", "content"}:
            return None
        path, content = call.arguments.get("path"), call.arguments.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            return None
        try:
            if await asyncio.to_thread(matches, self.workspace, path, content):
                return ToolOutcome(f"Verified current contents of {path}")
        except (OSError, ValueError):
            # A missing or inaccessible target cannot establish the earlier outcome.
            return None
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        args = call.arguments.copy()
        offset = args.pop("offset", 0) if call.name == "read_file" else 0
        if (
            type(offset) is not int
            or offset < 0
            or call.name not in _TOOLS
            or args.keys() != set(_TOOLS[call.name][2])
            or not all(isinstance(x, str) for x in args.values())
        ):
            return ToolOutcome("Invalid tool or arguments", True)
        handlers = {
            "send_email": self.send,
            "fetch_url": self.fetch,
            "read_file": self.read,
            "write_file": self.write,
        }
        try:
            return await handlers[call.name](call, offset)
        except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
            return ToolOutcome(f"{call.name} failed: {type(exc).__name__}", True)

    async def send(self, call: ToolCall, offset: int) -> ToolOutcome:
        if self.smtp is None:
            return ToolOutcome("SMTP is not configured", True)
        return await asyncio.to_thread(self.smtp.send, call)

    async def fetch(self, call: ToolCall, offset: int) -> ToolOutcome:
        async with asyncio.timeout(20):
            return await _fetch(self.http, call.arguments["url"])

    async def read(self, call: ToolCall, offset: int) -> ToolOutcome:
        return ToolOutcome(
            await asyncio.to_thread(
                read, self.workspace, call.arguments["path"], offset
            )
        )

    async def write(self, call: ToolCall, offset: int) -> ToolOutcome:
        path = call.arguments["path"]
        context = staged(self.workspace, path, call.arguments["content"])
        publish: Callable[[], None] | None = None
        error: ToolOutcome | None = None

        @asynccontextmanager
        async def prepare() -> AsyncIterator[None]:
            nonlocal publish, error
            stack = ExitStack()
            try:
                try:
                    publish = await before_cleanup(
                        asyncio.to_thread(stack.enter_context, context)
                    )
                except (ValueError, OSError) as exc:
                    error = ToolOutcome(
                        f"write_file failed: {type(exc).__name__}", True
                    )
                yield
            finally:
                await asyncio.to_thread(stack.close)

        def commit(db: sqlite3.Connection, turn: Turn) -> ToolOutcome:
            if error:
                return error
            assert publish
            try:
                publish()
            except OSError as exc:
                return ToolOutcome(f"write_file failed: {type(exc).__name__}", True)
            crashpoint("tool.executing")
            return ToolOutcome(f"Wrote {path}")

        return ToolWrite(write=commit, guard=prepare())


class _PageText(HTMLParser):
    _hidden = ("script", "style", "noscript", "svg")
    _headings = ("h1", "h2", "h3", "h4", "h5", "h6")
    _blocks = ("title", "p", "div", "section", "article", "li", "br", "tr", "td", "th")

    def __init__(self, address: str) -> None:
        super().__init__()
        self.address = address
        self.parts: list[str] = []
        self.depth = 0
        self.link: tuple[str, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._hidden:
            self.depth += 1
        if self.depth:
            return
        if tag in self._blocks or tag in self._headings:
            self.parts.append("\n")
        elif tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            self.link = (
                (href, len(self.parts)) if href and not href.startswith("#") else None
            )

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden:
            self.depth = max(0, self.depth - 1)
        if self.depth:
            return
        if tag in self._blocks or tag in self._headings:
            self.parts.append("\n")
        elif tag == "a" and self.link:
            href, start = self.link
            self.link = None
            label = "".join(self.parts[start:]).strip()
            try:
                target = urljoin(self.address, href)
            except ValueError:
                # A malformed link still has a readable label.
                return
            if label and target != label and target.startswith(("http://", "https://")):
                self.parts.append(f" ({target}) ")

    def handle_data(self, data: str) -> None:
        if not self.depth:
            self.parts.append(data.replace("\n", " "))

    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return "\n".join(line for line in lines if line)


def _render(data: bytearray, address: str, media: str) -> ToolOutcome:
    if media == "application/json":
        try:
            text = json.dumps(
                json.loads(data),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        except (ValueError, RecursionError):
            return ToolOutcome("Invalid JSON response", True)
    else:
        text = data.decode(errors="replace")
        if media == "text/html":
            page = _PageText(address)
            page.feed(text)
            page.close()
            text = page.text()
    if len(text) > _MAX_TEXT:
        # The executor previews only the beginning of long tool results.
        note = f"[Truncated: {len(text) - _MAX_TEXT} characters omitted from the end]"
        text = note + "\n" + text[:_MAX_TEXT]
    return ToolOutcome(text)


async def _fetch(http: httpx.AsyncClient, address: str) -> ToolOutcome:
    url = httpx.URL(address)
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.port is not None
    ):
        return ToolOutcome("Expected a public web URL on its standard port", True)
    hosts = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host, None, type=socket.SOCK_STREAM
    )
    ips = [ip_address(entry[4][0]) for entry in hosts]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        return ToolOutcome("Expected a public host", True)

    # Connect to the vetted address without another DNS lookup. Keep the hostname for TLS.
    request = httpx.Request(
        "GET",
        url.copy_with(host=str(ips[0])),
        headers={
            "Host": url.netloc.decode("ascii"),
            "Accept-Encoding": "identity",
            "Connection": "close",
        },
        extensions={"sni_hostname": url.raw_host.decode("ascii")},
    )
    response = await http.send(request, stream=True, auth=None, follow_redirects=False)
    try:
        response.raise_for_status()
        media = (
            response.headers.get("content-type", "").partition(";")[0].strip().lower()
        )
        if media.startswith("application/") and media.endswith("+json"):
            media = "application/json"
        if response.headers.get("content-encoding", "identity") != "identity":
            return ToolOutcome("Expected an uncompressed response", True)
        if not media.startswith("text/") and media not in {
            "application/json",
            "application/xml",
        }:
            return ToolOutcome("Expected uncompressed text, JSON or XML", True)
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > _MAX_BYTES:
                return ToolOutcome("Page exceeds 4 MiB size limit", True)
            data.extend(chunk)
        return await asyncio.to_thread(_render, data, address, media)
    finally:
        await response.aclose()
