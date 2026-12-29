"""Actual isolated Chromium controls with synthetic material, and the owner's route to them."""

import asyncio
import base64
import contextlib
import hashlib
import json
import struct
import tempfile
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import httpx
import pytest

from computer.broker import desk as broker_desk
from dqx.app.http import create_app
from dqx.app.pages import computer
from dqx.app.pages.compose import Data, InvalidPage
from dqx.app.pages.computer import Computer
from dqx.app.pages.materials import additions
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests import pages
from tests.test_http import AUTH, assert_error

# The broker below starts desk.cjs itself while DQX must not.
spawn = asyncio.create_subprocess_exec
type Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@pytest.fixture
def no_children(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a broker-backed desk started a local process")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)


@contextlib.asynccontextmanager
async def broker(handle: Handler) -> AsyncIterator[Path]:
    # macOS caps unix socket paths near 104 bytes, shorter than pytest's tmp_path.
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        path = Path(home) / "control.sock"
        server = await asyncio.start_unix_server(handle, path)
        try:
            yield path
        finally:
            server.close()
            await server.wait_closed()


@pytest.fixture
async def desk() -> AsyncIterator[Computer]:
    browser = Computer()
    status = browser.info()
    if not status["available"]:
        pytest.skip(status["issue"])
    try:
        yield browser
    finally:
        await browser.aclose()


def command(frame: Data, action: str, **args: str | int) -> Data:
    return {
        "action": action,
        "session": frame["session"],
        "version": frame["version"],
        **args,
    }


async def test_unknown_target_and_non_text_capabilities_never_start_chrome() -> None:
    desk = Computer()
    for request in (
        {"action": "open", "target": "https://example.org"},
        {"action": "open", "target": "osaka", "url": "https://example.org"},
        {"action": "open", "target": "snapshot", "text": "unbound"},
        {"action": "type", "text": "anything"},
        {"action": "open", "target": "osaka", "profile": "default"},
    ):
        with pytest.raises(InvalidPage):
            await desk.run(request)
    with pytest.raises(InvalidPage):
        await desk.open_snapshot("空白", " \t \n")
    assert not desk.windows


async def test_live_osaka_takes_one_click_per_frame_and_reads_back(
    desk: Computer,
) -> None:
    start = await desk.run({"action": "open", "target": "osaka"})
    assert start["canNext"] and "19:00" not in start["text"]
    capture = base64.b64decode(start["image"].split(",")[1], validate=True)
    assert capture.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", capture[16:24]) == (start["width"], start["height"])
    options = await desk.run(command(start, "next"))
    assert options["needsOwner"] and not options["canNext"]
    assert "19:00" in options["text"] and options["image"] != start["image"]
    key = start["session"]
    with pytest.raises(InvalidPage, match="接管"):
        await desk.run(command(options, "click", x=726, y=443))
    manual = await desk.run(command(options, "takeover"))
    with pytest.raises(InvalidPage, match="接管"):
        await desk.observe(key)
    with pytest.raises(InvalidPage, match="接管"):
        await desk.observe(key, dy=120)
    with pytest.raises(InvalidPage, match="接管"):
        await desk.run(command(manual, "next"))
    with pytest.raises(InvalidPage, match="交还"):
        await desk.extract(key, manual["version"])
    for x, y in ((1024, 0), (2, 768), (-1, 99), (True, 0)):
        with pytest.raises(InvalidPage):
            await desk.run(command(manual, "click", x=x, y=y))
    # A double click and a second tab can present the same screenshot.
    request = command(manual, "click", x=726, y=443)
    pair = await asyncio.gather(
        desk.run(request), desk.run(request), return_exceptions=True
    )
    assert sum(isinstance(r, InvalidPage) for r in pair) == 1
    selected = await desk.run(command(manual, "read"))
    assert "已选 19:00" in selected["text"]
    revised = await desk.run(command(selected, "click", x=260, y=443))
    returned = await desk.run(command(revised, "release"))
    assert not returned["needsOwner"]
    with pytest.raises(InvalidPage):
        await desk.extract(key, selected["version"])
    material = await desk.extract(key, returned["version"])
    assert "已选 17:00" in material["text"] and "未预约" in material["text"]
    assert additions([material])[0]["text"] == material["text"]
    observation = await desk.observe(key)
    assert observation["text"] == returned["text"]
    assert not observation.keys() & {"image", "session", "source"}
    window = desk.windows[key]
    assert window.home and window.process
    home = Path(window.home.name)
    assert await desk.run(command(returned, "close")) == {"closed": True}
    assert (
        not await asyncio.to_thread(home.exists)
        and window.process.returncode is not None
    )
    with pytest.raises(InvalidPage):
        await desk.observe(key)


async def test_search_pin_and_extract_only_the_selected_material(
    desk: Computer,
) -> None:
    lines = [f"虚构旅馆 {n} · 每晚 {n * 25 + 580} 元。" for n in range(45)]
    lines[0] = "<strong>验证码方案的公开说明</strong> · https://example.org"
    lines[24] = "大阪汐灯旅馆 · 步行到餐厅 12 分钟，含早餐，每晚 825 元。"
    lines[25] = "相邻但没有选中的第二间旅馆。"
    start = await desk.open_snapshot("大阪报价（样例）", "\n".join(lines))
    key = start["session"]
    assert lines[0] in start["text"]
    assert lines[24] not in (await desk.extract(key, start["version"]))["text"]
    after = await desk.observe(key, 600)
    assert after["first"] > start["first"] and lines[0] not in after["text"]
    with pytest.raises(InvalidPage):
        await desk.run(command(start, "takeover"))
    fresh = await desk.run(command(start, "read"))
    match = await desk.run(command(fresh, "locate", query="汐灯旅馆"))
    assert match["first"] == 25 and lines[24] in match["text"]
    user = await desk.run(command(match, "takeover"))
    pinned = await desk.run(command(user, "click", x=300, y=135))
    assert pinned["pinned"] == [25]
    cleared = await desk.run(command(pinned, "click", x=300, y=135))
    assert not cleared["pinned"]
    chosen = await desk.run(command(cleared, "click", x=300, y=135))
    scrolled = await desk.run(command(chosen, "scroll", dy=600))
    assert lines[24] not in scrolled["text"]
    returned = await desk.run(command(scrolled, "release"))
    source = await desk.extract(key, returned["version"])
    assert source["text"].splitlines()[1:] == [lines[24]]
    assert source == returned["source"]
    assert "第 25 段" in source["text"]


async def test_workspace_shutdown_cleans_an_idle_tab(
    desk: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(computer, "_IDLE_SECONDS", 0)
    start = await desk.open_snapshot("短材料", "此段仅供当前页面使用。")
    handle = desk.windows[start["session"]]
    assert handle.process and handle.home
    home = Path(handle.home.name)
    # The idle callback gets its own event-loop turn, without a timing sleep.
    await asyncio.wait_for(handle.process.wait(), timeout=15)
    await desk.aclose()
    assert not await asyncio.to_thread(home.exists)
    with pytest.raises(InvalidPage):
        await desk.run(command(start, "read"))


async def test_without_the_broker_nothing_starts_on_this_host(
    no_children: None,
) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        socket = Path(home) / "control.sock"
        desk = Computer(socket)
        status = desk.info()
        assert not status["available"] and "电脑服务" in status["issue"]
        with pytest.raises(InvalidPage, match="电脑服务"):
            await desk.run({"action": "open", "target": "osaka"})
        with pytest.raises(InvalidPage, match="电脑服务"):
            await desk.open_snapshot("短材料", "此段仅供当前页面使用。")
        # A stale path that nobody answers fails the window, with no local fallback.
        socket.touch()
        assert desk.info()["available"]
        with pytest.raises(InvalidPage, match=computer._FAILURE):
            await desk.run({"action": "open", "target": "osaka"})
        assert not desk.windows
        await desk.aclose()


async def test_a_broker_that_hangs_up_fails_the_window_at_once(
    no_children: None,
) -> None:
    async def refuse(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.close()

    async with broker(refuse) as socket:
        desk = Computer(socket)
        try:
            # EOF must fail the request now, not at the 45-second open timeout.
            async with asyncio.timeout(5):
                with pytest.raises(InvalidPage, match=computer._FAILURE):
                    await desk.run({"action": "open", "target": "osaka"})
            assert not desk.windows
        finally:
            await desk.aclose()


async def test_the_broker_holds_two_windows_each_on_its_own_connection(
    no_children: None,
) -> None:
    frame = {
        "image": "iVBORw0KGgo=",
        "opened": False,
        "title": "大阪",
        "width": 1024,
        "height": 768,
        "text": "",
    }
    heard: list[list[Data]] = []
    hung_up: list[bool] = []

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        lines: list[Data] = []
        heard.append(lines)
        while line := await reader.readline():
            lines.append(json.loads(line))
            if len(lines) > 1:
                writer.write(json.dumps(frame).encode() + b"\n")
                await writer.drain()
        hung_up.append(True)
        writer.close()

    async with broker(answer) as socket:
        desk = Computer(socket)
        try:
            for _ in range(2):
                await desk.run({"action": "open", "target": "osaka"})
            with pytest.raises(InvalidPage, match="两个"):
                await desk.open_snapshot("短材料", "此段仅供当前页面使用。")
            assert len(desk.windows) == len(heard) == 2
            assert all(
                w.process is None and w.home is None for w in desk.windows.values()
            )
        finally:
            await desk.aclose()
    # Shutdown hung up on both, which is the broker's cue to end each container.
    assert hung_up == [True, True]
    for hello, opened in heard:
        assert hello == {"desk": True} and opened["action"] == "open"


async def test_live_osaka_through_the_host_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = Computer()
    status = local.info()
    if not status["available"]:
        pytest.skip(status["issue"])
    hello: list[bytes] = []
    children: list[asyncio.subprocess.Process] = []

    async def control(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        # The broker's serve() reads this line before desk() relays the rest.
        hello.append(await reader.readline())
        await broker_desk(reader, writer)

    with tempfile.TemporaryDirectory(prefix="dqx-browser-") as home:

        async def run(
            program: str, *args: str, stdin: int, stdout: int, stderr: int
        ) -> Process:
            # The broker's docker run, played by local Node. DQX starts nothing.
            assert (program, args[0]) == ("/usr/bin/docker", "run")
            child = await spawn(
                local.node,
                str(local.base / "desk" / "desk.cjs"),
                str(local.core),
                local.chrome,
                cwd=home,
                env={"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin"},
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
            )
            children.append(child)
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", run)
        async with broker(control) as socket:
            desk = Computer(socket)
            try:
                start = await desk.run({"action": "open", "target": "osaka"})
                assert start["canNext"] and "19:00" not in start["text"]
                window = desk.windows[start["session"]]
                assert window.process is None and window.home is None
                options = await desk.run(command(start, "next"))
                assert options["needsOwner"] and "19:00" in options["text"]
                assert await desk.run(command(options, "close")) == {"closed": True}
                assert not desk.windows
                # Hanging up is all it takes to end the desk behind the broker.
                (child,) = children
                await asyncio.wait_for(child.wait(), 15)
            finally:
                await desk.aclose()
                for child in children:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
    assert hello == [b'{"desk": true}\n']


async def test_the_route_opens_only_a_current_source_of_the_owners_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[str, str]] = []

    async def snapshot(self: Computer, title: str, text: str) -> Data:
        opened.append((title, text))
        return {"session": "s", "version": 0}

    monkeypatch.setattr(Computer, "open_snapshot", snapshot)
    async with SQLiteStore(tmp_path, Clock(100)) as store:
        directory = await pages.initialize(store)
        lib = pages.library(directory, str)
        material = {"type": "text", "name": "大阪报价", "text": "汐灯旅馆 825 元。"}
        await lib.act(
            None, {"request_id": "start", "goal": "比价", "sources": [material]}
        )
        app = create_app(
            lib.runtime, hashlib.sha256(b"test-only").hexdigest(), bots=directory
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
        ) as client:
            assert_error(await client.get("computer"), 401, "unauthorized")
            assert_error(await client.post("computer", json={}), 401, "unauthorized")
            client.headers.update(AUTH)
            info = (await client.get("computer")).raise_for_status().json()
            assert set(info) == {"available", "issue", "targets"}
            assert [t["id"] for t in info["targets"]] == ["osaka"]
            assert info["available"] == (not info["issue"])
            for body in (
                {"action": "type", "text": "anything"},
                {"action": "open", "target": "https://example.org"},
            ):
                assert_error(
                    await client.post("computer", json=body), 422, "invalid_request"
                )

            (page,) = (await client.get("pages")).json()["pages"]
            request = {
                "action": "snapshot",
                "id": page["id"],
                "revision": page["revision"],
                "source": page["sources"][0]["id"],
            }
            for change, status, code in (
                ({"revision": page["revision"] - 1}, 409, "item_conflict"),
                ({"source": "elsewhere"}, 422, "invalid_request"),
                ({"id": "missing"}, 404, "not_found"),
            ):
                assert_error(
                    await client.post("computer", json=request | change), status, code
                )
            assert not opened
            await client.post("computer", json=request)
            assert opened == [("大阪报价", "汐灯旅馆 825 元。")]
        # With the computer service configured, the page reports the broker only.
        remote = create_app(
            lib.runtime,
            hashlib.sha256(b"test-only").hexdigest(),
            bots=directory,
            broker=tmp_path / "control.sock",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=remote),
            base_url="http://test/api/",
            headers=AUTH,
        ) as client:
            info = (await client.get("computer")).raise_for_status().json()
            assert not info["available"] and "电脑服务" in info["issue"]
