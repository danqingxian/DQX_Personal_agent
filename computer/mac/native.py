"""Small, owner-mediated macOS operations. No remote file paths or shell commands."""

import asyncio
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .program import Tool

APPS = ("Safari", "TextEdit", "Preview", "Calendar", "Notes", "Calculator")
LIMIT = 32 * 1024


def selected_text(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT or b"\0" in data:
        raise ValueError("Expected a short text file")
    return data.decode("utf-8-sig")


def launch_args(args: dict[str, Any]) -> list[str]:
    app = args.get("app")
    if app not in APPS or set(args) - {"app", "url"}:
        raise ValueError("Unsupported app")
    command = ["/usr/bin/open", "-a", app]
    if "url" in args:
        url = args["url"]
        if (
            app != "Safari"
            or not isinstance(url, str)
            or not url.startswith("https://")
        ):
            raise ValueError("Expected an HTTPS URL in Safari")
        parsed = urlsplit(url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or any(c.isspace() for c in url)
        ):
            raise ValueError("Invalid URL")
        command.append(url)
    return command


async def perform(args: dict[str, Any], *, choose: bool) -> dict[str, Any]:
    try:
        if choose:
            if args:
                raise ValueError("Only the Mac owner can select a file")
            command = [
                "/usr/bin/osascript",
                "-e",
                'POSIX path of (choose file with prompt "将所选文本的内容发给 DQX 和模型。只选愿意分享的文件，最大 32 KB。")',
            ]
        else:
            command = launch_args(args)
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            async with asyncio.timeout(90):
                output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise ValueError("Cancelled or failed")
        content = (
            await asyncio.to_thread(
                selected_text, Path(output.decode().removesuffix("\n"))
            )
            if choose
            else "macOS accepted the open request."
        )
        return {"content": content, "is_error": False}
    except (ValueError, OSError, TimeoutError):
        return {
            "content": "Mac operation cancelled, unsupported or unavailable.",
            "is_error": True,
        }


def native_tools() -> dict[str, Tool]:
    def tool(name: str, description: str, properties: dict[str, Any]) -> Tool:
        return Tool(
            {
                "name": name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": ["app"] if properties else [],
                    "additionalProperties": False,
                },
                "replay": "never",
                "rule": {
                    "clean": "ask",
                    "tainted": "deny",
                    "outward": True,
                    "reads_external": not properties,
                },
            },
            lambda args: perform(args, choose=not properties),
        )

    return {
        "mac_open": tool(
            "mac_open",
            "Open a local app on the owner's Mac. Optional HTTPS URL for Safari in the owner's browser session. Cannot read the page.",
            {"app": {"type": "string", "enum": list(APPS)}, "url": {"type": "string"}},
        ),
        "mac_choose_text": tool(
            "mac_choose_text",
            "Ask the Mac owner to pick a UTF-8 text file up to 32 KB to share with DQX. Never request credentials.",
            {},
        ),
    }
