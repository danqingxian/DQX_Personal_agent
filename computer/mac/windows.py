"""The same two owner-mediated operations on a Windows computer.

They keep the Mac tools' limits: no command, no path and no file name ever comes
from dqx. The owner approves each call in DQX, and picks the file on this screen.
"""

import asyncio
import base64
import os
import stat
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .program import Tool

BROWSER = "Browser"
_PROGRAMS = {
    "Notepad": "notepad.exe",
    "Calculator": "calc.exe",
    "Paint": "mspaint.exe",
}
APPS = (BROWSER, *_PROGRAMS)
LIMIT = 32 * 1024

# Fixed text. The chosen path comes back as base64 because the console's code page
# would lose characters it does not have.
_PICK = """
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false}
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = '将所选文本的内容发给 DQX 和模型。只选愿意分享的文件，最大 32 KB。'
$dialog.Filter = '文本文件|*.txt;*.md;*.csv;*.log;*.json|所有文件|*.*'
if ($dialog.ShowDialog($owner) -ne 'OK') { exit 1 }
[Console]::Out.Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dialog.FileName)))
"""


def decoded(data: bytes) -> str:
    """Text as Windows programs save it: UTF-8, UTF-16 with a mark, or the Chinese code page."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\0" in data:
        raise ValueError("Expected a text file")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def selected_text(path: Path) -> str:
    """The content of a file the owner picked. Links are refused, so what was picked is what is read."""
    seen = os.lstat(path)
    linked = getattr(seen, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if linked or not stat.S_ISREG(seen.st_mode):
        raise ValueError("Expected a regular file")
    with path.open("rb") as source:
        if not os.path.samestat(seen, os.fstat(source.fileno())):
            raise ValueError("The file changed")
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Expected a short text file")
    return decoded(data)


def target(args: dict[str, Any]) -> str:
    """The one thing to open: a web address in the default browser, or a program of this Windows."""
    app = args.get("app")
    if (
        app not in APPS
        or set(args) - {"app", "url"}
        or (app == BROWSER) != ("url" in args)
    ):
        raise ValueError("Unsupported app")
    if app != BROWSER:
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return str(Path(root) / "System32" / _PROGRAMS[app])
    url = args["url"]
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2000:
        raise ValueError("Expected an HTTPS URL")
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username is not None
        or any(c.isspace() or c in '"<>|^`' or ord(c) < 32 for c in url)
    ):
        raise ValueError("Invalid URL")
    return url


def _open(what: str) -> None:
    if sys.platform != "win32":
        raise OSError("Only on Windows")
    os.startfile(what)


async def _choose() -> str:
    command = base64.b64encode(_PICK.encode("utf-16-le")).decode()
    process = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-STA",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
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
    chosen = base64.b64decode(output.strip(), validate=True).decode()
    return await asyncio.to_thread(selected_text, Path(chosen))


async def perform(args: dict[str, Any], *, choose: bool) -> dict[str, Any]:
    try:
        if choose:
            if args:
                raise ValueError("Only the owner can select a file")
            content = await _choose()
        else:
            await asyncio.to_thread(_open, target(args))
            content = "Windows accepted the open request."
        return {"content": content, "is_error": False}
    except (ValueError, OSError, TimeoutError):
        return {
            "content": "Cancelled, unsupported or unavailable on this computer.",
            "is_error": True,
        }


def native_tools() -> dict[str, Tool]:
    def tool(
        name: str, description: str, properties: dict[str, Any], *required: str
    ) -> Tool:
        return Tool(
            {
                "name": name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": list(required),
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
        "pc_open": tool(
            "pc_open",
            "Open something on the owner's Windows computer: Browser with an HTTPS url in the owner's own default "
            "browser session, or a small Windows program without url. Cannot read the page or the program.",
            {"app": {"type": "string", "enum": list(APPS)}, "url": {"type": "string"}},
            "app",
        ),
        "pc_choose_text": tool(
            "pc_choose_text",
            "Ask the owner to pick a text file up to 32 KB on their Windows computer to share with DQX. "
            "Never request credentials.",
            {},
        ),
    }
