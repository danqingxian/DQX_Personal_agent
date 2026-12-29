"""Cloud desktop actions and control socket shared by DQX and the host broker."""

import asyncio
import json
from pathlib import Path
from typing import Any

type Data = dict[str, Any]
SOCKET = Path("/run/dqx-next-computer/control.sock")
REQUEST_LIMIT = 128 * 1024
REPLY_LIMIT = 8 * 1024 * 1024

SLUG = r"[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?"
JOB_ACTIONS = ("run", "job", "cancel_job")
SERVICE_ACTIONS = ("serve", "status", "restart", "stop", "open_app")
# Only install sends project arguments outside the local machine.
LOCAL_PROJECT_ACTIONS = (
    "projects",
    "create",
    "write",
    "preview",
    *JOB_ACTIONS,
    *SERVICE_ACTIONS,
)
PROJECT_ACTIONS = (*LOCAL_PROJECT_ACTIONS, "install")


LOCAL_DISPLAY_ACTIONS = ("look", "launch", "scroll", "present")
DISPLAY_ACTIONS = (
    *LOCAL_DISPLAY_ACTIONS,
    "open_url",
    "click",
    "confirm_click",
    "double_click",
    "typing",
    "press",
    "hotkey",
)


def desktop_action(args: Data) -> str:
    # A path selects the file writer. Never type that content into a window.
    kind = args.get("action")
    if kind == "typing" and "path" in args:
        return "write"
    return kind if isinstance(kind, str) else ""


async def exchange(message: Data, path: Path) -> Data:
    body = json.dumps(message, ensure_ascii=False).encode()
    if len(body) > REQUEST_LIMIT:
        raise ValueError("Control request too large")
    async with asyncio.timeout(65):
        reader, writer = await asyncio.open_unix_connection(path, limit=REPLY_LIMIT)
        try:
            writer.write(body + b"\n")
            await writer.drain()
            try:
                reply = json.loads(await reader.readline())
            except ValueError as exc:
                raise OSError("Computer broker unavailable") from exc
            if not isinstance(reply, dict):
                raise OSError("Invalid computer broker response")
            return reply
        finally:
            writer.close()
