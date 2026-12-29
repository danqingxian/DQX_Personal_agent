import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from dqx.hands.tools import Tools
from dqx.runtime.types import Replay, ToolCall, ToolOutcome


def call(name: str, **args: str) -> ToolCall:
    return ToolCall("execution", "turn", "call", name, args, Replay.SAFE)


async def test_workspace_writes_replace_and_reject_escapes(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    outside = tmp_path / "private"
    outside.write_text("untouched")
    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, root)
        write = call("write_file", path="notes/message", content="你好")
        for _ in range(2):
            assert not (await tools.start(write)).is_error
        assert (root / "notes/message").read_text() == "你好"
        (root / "link").symlink_to(outside)
        (root / "parent").symlink_to(tmp_path, target_is_directory=True)
        for path in ("../private", str(outside), "parent/private", "link"):
            result = await tools.start(call("write_file", path=path, content="no"))
            assert result.is_error
        assert outside.read_text() == "untouched"


@pytest.fixture
async def dns(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    dns = AsyncMock(return_value=[(0, 0, 0, "", ("2000::1", 0))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    return dns


async def test_fetch_bounds_origin_and_content(tmp_path: Path, dns: AsyncMock) -> None:
    def respond(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "2000::1"
        assert req.headers["host"] == req.extensions["sni_hostname"] == "page.test"
        assert "authorization" not in req.headers
        assert req.headers["accept-encoding"] == "identity"
        match req.url.path:
            case "/text":
                return httpx.Response(200, text="hello")
            case "/binary":
                return httpx.Response(200, content=b"bytes")
            case "/redirect":
                return httpx.Response(302, headers={"Location": "http://localhost"})
            case "/large":
                return httpx.Response(200, text="x" * (4 * 1024 * 1024 + 1))
            case _:
                pytest.fail("Unexpected URL reached the network")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        follow_redirects=True,
        headers={"Authorization": "not-for-the-page"},
    ) as http:
        tools = Tools(http, tmp_path)
        text = await tools.start(call("fetch_url", url="https://page.test/text"))
        assert text == ToolOutcome("hello")
        for path in ("binary", "large", "redirect"):
            assert (
                await tools.start(call("fetch_url", url=f"https://page.test/{path}"))
            ).is_error
        for address in ("https://page.test:8443/text", "http://user:@page.test/text"):
            assert (await tools.start(call("fetch_url", url=address))).is_error
        dns.return_value = [(0, 0, 0, "", ("::1", 0))]
        for address in (
            "https://page.test/text",
            "file:///private",
            "http://localhost",
        ):
            assert (await tools.start(call("fetch_url", url=address))).is_error


async def fetch(tmp_path: Path, response: httpx.Response) -> ToolOutcome:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: response)
    ) as http:
        return await Tools(http, tmp_path).start(
            call("fetch_url", url="https://page.test/jobs")
        )


@pytest.mark.usefixtures("dns")
async def test_fetch_extracts_job_text_after_large_script(tmp_path: Path) -> None:
    html = f"""
        <style>hidden</style><script>{"x" * 948_000}</script>
        <noscript>Install a browser</noscript><svg><text>icon</text></svg>
        <h1>后端   实习生</h1><p>Build <strong>tools</strong> &amp; APIs.</p>
        <a href="/apply?id=1">Apply</a><a href="#top">Top</a>
        <p><a href="https://page.test">https://page.test</a></p>
    """
    assert await fetch(tmp_path, httpx.Response(200, html=html)) == ToolOutcome(
        "后端 实习生\nBuild tools & APIs.\nApply (https://page.test/apply?id=1) Top\nhttps://page.test"
    )


@pytest.mark.usefixtures("dns")
@pytest.mark.parametrize("media", ["application/json", "application/ld+json"])
async def test_fetch_compacts_json(tmp_path: Path, media: str) -> None:
    response = httpx.Response(
        200,
        headers={"Content-Type": media + "; charset=utf-8"},
        text=' { "title": "后端 实习生", "locations": [ "A", "B" ] } ',
    )
    assert await fetch(tmp_path, response) == ToolOutcome(
        '{"title":"后端 实习生","locations":["A","B"]}'
    )


@pytest.mark.usefixtures("dns")
async def test_fetch_truncates_xml_by_character(tmp_path: Path) -> None:
    body = "<job>" + "职" * 48_112 + "</job>"
    response = httpx.Response(
        200, headers={"Content-Type": "application/xml"}, text=body
    )
    result = await fetch(tmp_path, response)
    assert not result.is_error
    note, content = result.content.split("\n", 1)
    assert "Truncated" in note and "123 characters" in note
    assert content == body[:48_000]


async def test_argument_errors_name_what_to_fix(tmp_path: Path) -> None:
    def raw(name: str, args: dict[str, object]) -> ToolCall:
        return ToolCall("execution", "turn", "call", name, args, Replay.SAFE)

    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, tmp_path)
        cases = [
            (
                raw("read_file", {"file": "a.md"}),
                "missing path; unexpected file. Expected path and an optional offset.",
            ),
            (
                raw("read_file", {"path": "a.md", "offset": -1}),
                "offset must be an integer from 0. Expected path and an optional offset.",
            ),
            (
                raw("write_file", {"path": "a.md", "content": 3}),
                "content must be a string. Expected path, content.",
            ),
        ]
        for bad, problem in cases:
            message = f"Invalid {bad.name} arguments: {problem}"
            assert await tools.start(bad) == ToolOutcome(message, True)
        unknown = raw("delete_file", {"path": "a.md"})
        assert await tools.start(unknown) == ToolOutcome(
            "Unknown tool delete_file", True
        )


async def test_search_is_opt_in_and_sends_only_the_query_to_the_provider(
    tmp_path: Path, dns: AsyncMock
) -> None:
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/xml"},
            text="<rss><channel><item><title>Docs</title><link>https://docs.test/start</link></item><item><link>file:///example</link></item></channel></rss>",
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"Authorization": "private"}
    ) as http:
        search = call("web_search", query="a & q=other")
        assert (await Tools(http, tmp_path).start(search)).is_error
        assert not seen
        result = await Tools(http, tmp_path, web_search=True).start(search)
        assert (
            not result.is_error
            and "https://docs.test/start" in result.content
            and "file:" not in result.content
        )
        assert len(seen) == 1 and "authorization" not in seen[0].headers
        assert seen[0].url.params.get_list("q") == ["a & q=other"]
