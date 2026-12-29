"""One Playwright desk: a local child with private pipes and an empty temporary
home, or a throwaway container that the host broker runs behind its socket."""

import asyncio
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ..compose import Data

_LIMIT = 6 * 1024**2


@dataclass
class Window:
    title: str = ""
    lines: list[str] = field(default_factory=list)
    truncated: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    process: asyncio.subprocess.Process | None = None
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    home: tempfile.TemporaryDirectory[str] | None = None
    timer: asyncio.TimerHandle | None = None
    user: bool = False
    version: int = 0
    more: bool = False

    async def start(
        self, broker: Path | None, base: Path, node: str, core: Path, chrome: str
    ) -> Data:
        if broker:
            # The broker starts desk.cjs in a container. After this one line the
            # connection carries the same lines as the child's stdin and stdout.
            self.reader, self.writer = await asyncio.open_unix_connection(
                broker, limit=_LIMIT
            )
            self.writer.write(b'{"desk": true}\n')
            await self.writer.drain()
        else:
            self.home = tempfile.TemporaryDirectory(prefix="dqx-browser-")
            self.process = await asyncio.create_subprocess_exec(
                node,
                str(base / "desk" / "desk.cjs"),
                str(core),
                chrome,
                cwd=self.home.name,
                env={
                    "HOME": self.home.name,
                    "TMPDIR": self.home.name,
                    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                },
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_LIMIT,
                start_new_session=True,
            )
            self.reader, self.writer = self.process.stdout, self.process.stdin
        if self.lines:
            return {"kind": "snapshot", "title": self.title, "lines": self.lines}
        return {"kind": "osaka"}

    async def send(self, command: Data) -> Data:
        if not self.reader or not self.writer:
            raise OSError
        async with asyncio.timeout(45 if command["action"] == "open" else 15):
            self.writer.write(json.dumps(command).encode() + b"\n")
            await self.writer.drain()
            # A closed pipe or connection reads as b"", which fails to parse.
            frame = json.loads(await self.reader.readline())
        if not isinstance(frame, dict) or not frame.get("image"):
            raise OSError
        return frame

    async def close(self) -> None:
        proc = self.process
        if proc and proc.returncode is None:
            # EOF closes the child and its Chromium. Drain any in-flight PNG so
            # a cancelled owner request cannot block shutdown on a full pipe.
            if proc.stdin:
                proc.stdin.close()
            try:
                async with asyncio.timeout(6):
                    await proc.communicate()
            except TimeoutError:
                if proc.returncode is None:
                    proc.terminate()
                try:
                    async with asyncio.timeout(4):
                        await proc.communicate()
                except TimeoutError:
                    if proc.returncode is None:
                        proc.kill()
                    await proc.communicate()
        elif proc is None and self.writer:
            # Hanging up is what makes the broker end the container.
            self.writer.transport.abort()
        if self.home:
            await asyncio.to_thread(self.home.cleanup)

    def _excerpt(self, raw: Data) -> Data:
        first, last = raw["first"], raw["last"]
        pins = raw["pins"]
        text = raw["text"]
        note = f"第 {first}–{last} 段，共 {len(self.lines)} 段。"
        caption = f"画面内第 {first}–{last} 段"
        if pins:
            text = "\n".join(self.lines[n - 1] for n in pins)
            caption = f"已标记 {len(pins)} 段"
            if len(pins) <= 12:
                caption = f"已标记第 {'、'.join(map(str, pins))} 段"
            note += f"{caption}，只带回标记原文。"
        elif self.user:
            note += "点击一段即可标记，再点一次取消。"
        else:
            note += "接管后可点选原文。不标记时带回画面内的段落。"
        if "matched" in raw:
            match = raw["matched"]
            note = (
                f"定位到第 {match} 段。" if match else "未找到，请缩短关键词。"
            ) + note
        heading = f"《{self.title}》 · {caption}\n"
        truncated = self.truncated or len(heading + text) > 16000
        if truncated:
            heading += "来源较长，本次仅含部分原文。\n"
        return {
            "first": first,
            "last": last,
            "total": len(self.lines),
            "pinned": pins,
            "source": {
                "type": "text",
                "name": self.title[:220].replace("/", "／") + " · 摘录",
                "text": (heading + text)[:16000],
            },
            "needsOwner": False,
            "truncated": truncated,
            "note": note,
        }

    def _osaka(self, raw: Data) -> Data:
        needs_owner = False
        if self.more:
            note = "这是演练。下一步只查看这家虚构餐厅的双人时段。"
        elif choice := raw["selection"]:
            what = "可以改选，选好后交还给 DQX。" if self.user else "可以带回行程。"
            note = f"已选 {choice}，没有预约。{what}"
        else:
            needs_owner = not self.user
            prompt = "请点选一个时段。" if self.user else "我先停在这里，请接管后选择。"
            note = f"17:00 能坐窗边，19:00 可以晚点到。{prompt}"
        return {
            "source": {"type": "text", "name": raw["title"], "text": raw["text"]},
            "needsOwner": needs_owner,
            "truncated": False,
            "note": note,
        }

    def result(self, raw: Data) -> Data:
        self.more = raw["y"] < raw["bottom"] if self.lines else not raw["opened"]
        return {
            "target": "snapshot" if self.lines else "osaka",
            "version": self.version,
            "owner": "user" if self.user else "dqx",
            "title": raw["title"],
            "url": "",
            "width": raw["width"],
            "height": raw["height"],
            "image": "data:image/png;base64," + raw["image"],
            "text": raw["text"],
            "canNext": self.more and not self.user,
            **(self._excerpt(raw) if self.lines else self._osaka(raw)),
        }
