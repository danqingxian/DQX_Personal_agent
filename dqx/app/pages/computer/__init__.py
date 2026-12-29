"""Disposable browsers on the machine that runs DQX, for the signed-in owner only."""

import asyncio
import os
import secrets
import shutil
from pathlib import Path

from ..compose import Data, InvalidPage, string
from .window import Window

_CHROME = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
)
_EXPIRED = "这个浏览器已关闭或过期。请重新打开。"
_STALE = "画面有变化，请刷新后再操作。"
_INVALID = "这次浏览器操作不可用。"
_FAILURE = "隔离浏览器已断开，未重试操作。请重新打开。"
_IDLE_SECONDS = 600


def _command(body: Data) -> Data:
    action = body.get("action")
    fields = {"action", "request_id", "session", "version"}
    cmd = {"action": action}
    if action == "open":
        fields = {"action", "request_id", "target"}
        if body.get("target") != "osaka":
            raise InvalidPage("请从可用的浏览器资料中选择。")
    elif action == "click":
        fields.update(("x", "y"))
        for key, limit in (("x", 1024), ("y", 768)):
            n = body.get(key)
            if type(n) is not int or not 0 <= n < limit:
                raise InvalidPage(_INVALID)
            cmd[key] = n
    elif action == "scroll":
        fields.add("dy")
        dy = body.get("dy")
        if type(dy) is not int or not 1 <= abs(dy) <= 768:
            raise InvalidPage(_INVALID)
        cmd["dy"] = dy
    elif action == "locate":
        fields.add("query")
        cmd["query"] = string(body.get("query"), 240)
    elif action not in ("next", "read", "takeover", "release", "close"):
        raise InvalidPage(_INVALID)
    if set(body) - fields:
        raise InvalidPage(_INVALID)
    return cmd


class Computer:
    """One workspace, with separate short-lived browser processes for each tab."""

    def __init__(self, broker: Path | None = None) -> None:
        """With the host broker's control socket, each tab runs in a throwaway
        container and never as a child of DQX; without it, as a local child."""
        self.broker = broker
        self.base = Path(__file__).resolve().parents[4] / "computer"
        # The release server.cjs is tested with, so its browserActions and the
        # core that drives them cannot drift apart.
        self.core = self.base / "node_modules/playwright-core"
        self.node = ""
        self.chrome = ""
        self.windows: dict[str, Window] = {}
        self._closing = False
        self._stopping: set[asyncio.Task[None]] = set()

    def info(self) -> Data:
        """Check dependencies without starting Chrome or contacting a website."""
        issue = ""
        if self.broker:
            # Node and Chrome live in the broker's image, not on this host.
            if not self.broker.exists():
                issue = (
                    "运行 DQX 的那台机器上的电脑服务没有运行。"
                    "请在那台机器上启动电脑服务。"
                )
        else:
            # Looked up on every call: the owner installs them while DQX keeps running.
            self.chrome = next((p for p in _CHROME if os.access(p, os.X_OK)), "")
            self.node = shutil.which("node") or ""
            if not self.chrome:
                issue = (
                    "运行 DQX 的那台机器上找不到 Chrome。请在那台机器上安装 "
                    "Google Chrome 或 Chromium（Linux 装到 /usr/bin，Mac 装到“应用程序”）。"
                )
            elif (
                not os.access(self.node, os.X_OK)
                or not (self.core / "index.js").is_file()
            ):
                issue = (
                    "运行 DQX 的那台机器上缺少 Node 或 Playwright。请在那台机器上安装 Node，"
                    "再在 DQX 的代码目录里运行 npm --prefix computer ci。"
                )
        return {
            "available": not issue,
            "issue": issue,
            "targets": [
                {
                    "id": "osaka",
                    "name": "大阪 · 汐灯晚餐",
                    "url": "",
                    "description": "虚构餐厅。看两个时段，选一个带回行程。这是演练，不会下单。",
                }
            ],
        }

    async def run(self, body: Data) -> Data:
        """For the authenticated owner UI only. A write consumes its frame version."""
        cmd = _command(body)
        if cmd["action"] == "open":
            return await self._open(Window())
        return await self._run(body, cmd, agent=False)

    async def open_snapshot(self, title: str, text: str) -> Data:
        """Show text the owner chose. No link, file path or markup is executed."""
        title = " ".join(string(title, 255).split())
        content = string(text, 1024**2)
        lines = [
            line[i : i + 300]
            for line in content[:16000].splitlines()
            if line.strip()
            for i in range(0, len(line), 300)
        ]
        if not lines:
            raise InvalidPage("没有可显示的原文。")
        return await self._open(Window(title, lines, len(content) > 16000))

    async def extract(self, session: str, version: int) -> Data:
        """Return only pinned paragraphs or the current viewport, on explicit handback."""
        view = await self._run(
            {"session": session, "version": version}, {"action": "extract"}, agent=False
        )
        return view["source"]

    async def observe(self, session: str, dy: int = 0) -> Data:
        """Read the current viewport or scroll it. Neither URLs nor clicks are inputs."""
        if type(dy) is not int:
            raise InvalidPage(_INVALID)
        cmd = _command({"action": "scroll", "dy": dy}) if dy else {"action": "read"}
        view = await self._run({"session": session}, cmd, agent=True)
        return {
            k: v for k, v in view.items() if k not in ("session", "image", "source")
        }

    async def _open(self, window: Window) -> Data:
        if self._closing:
            raise InvalidPage(_EXPIRED)
        if issue := self.info()["issue"]:
            raise InvalidPage(issue)
        # The broker runs at most two desk containers at a time.
        limit, count = (2, "两") if self.broker else (4, "四")
        if len(self.windows) >= limit:
            raise InvalidPage(f"已打开{count}个隔离浏览器。请先关掉一个。")
        key = secrets.token_urlsafe(24)
        self.windows[key] = window
        return await self._run({"session": key}, {"action": "open"}, agent=False)

    async def _run(self, body: Data, cmd: Data, *, agent: bool) -> Data:
        action = cmd["action"]
        key = body.get("session")
        if self._closing or not isinstance(key, str) or key not in self.windows:
            raise InvalidPage(_EXPIRED)
        window = self.windows[key]
        async with window.lock:
            if self.windows.get(key) is not window:
                raise InvalidPage(_EXPIRED)
            if agent and window.user:
                raise InvalidPage("主人正在接管，交还后 DQX 才能继续查看。")
            if not agent and action not in ("open", "read"):
                version = body.get("version")
                if type(version) is not int or version != window.version:
                    raise InvalidPage(_STALE)
            if action == "close":
                await asyncio.shield(self._stop(key))
                return {"closed": True}
            if (
                not agent
                and action in ("release", "click", "scroll")
                and not window.user
            ):
                raise InvalidPage("请先接管浏览器。")
            if action in ("takeover", "next", "extract") and window.user:
                raise InvalidPage("浏览器已由你接管，请先交还。")
            if action == "locate" and not window.lines:
                raise InvalidPage("请先打开一份材料。")
            if action == "next":
                if not window.more:
                    raise InvalidPage("当前页面需要你的选择，或已读到末尾。")
                if window.lines:
                    cmd.update(action="scroll", dy=600)
            if action in ("takeover", "release"):
                window.user = action == "takeover"
            if window.timer:
                window.timer.cancel()
            try:
                if action == "open":
                    cmd.update(
                        await window.start(
                            self.broker, self.base, self.node, self.core, self.chrome
                        )
                    )
                raw = await window.send(cmd | {"user": window.user})
                if action not in ("read", "extract"):
                    window.version += 1
                result = window.result(raw)
            except asyncio.CancelledError:
                await asyncio.shield(self._stop(key))
                raise
            except (OSError, ValueError, KeyError):
                await asyncio.shield(self._stop(key))
                raise InvalidPage(_FAILURE) from None
            window.timer = asyncio.get_running_loop().call_later(
                _IDLE_SECONDS, self._stop, key
            )
            return {"session": key, **result}

    def _stop(self, key: str) -> asyncio.Task[None]:
        # Remove the capability before waiting for Chrome. Cleanup survives a
        # disconnected UI request and can be joined at workspace shutdown.
        window = self.windows.pop(key)
        if window.timer:
            window.timer.cancel()
        task = asyncio.create_task(window.close())
        self._stopping.add(task)
        task.add_done_callback(self._stopping.discard)
        return task

    async def aclose(self) -> None:
        """Release every child at workspace shutdown."""
        self._closing = True
        for key, window in list(self.windows.items()):
            async with window.lock:
                if key in self.windows:
                    self._stop(key)
        await asyncio.gather(*self._stopping)
