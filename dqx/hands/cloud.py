"""AIO's display API on a private socket into an isolated Linux desktop."""

import asyncio
import base64
import html
import re
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from computer.protocol import SLUG
from dqx.runtime.types import ToolOutcome

from .navigation import navigate


def preview(text: str) -> str:
    # Untrusted JS gets an opaque origin, no shared storage, forms, popup or
    # top navigation. The child inherits the wrapper's resource policy.
    if not text or len(text) > 512 * 1024:
        raise ValueError("Invalid app")
    return f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src 'self' about:; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; base-uri 'none'; form-action 'none'">
<title>DQX · 应用预览</title>
<style>body{{margin:0}}iframe{{border:0;display:block;width:100vw;height:100dvh}}</style>
<iframe title="应用预览" sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc="{html.escape(text, quote=True)}"></iframe>
<script>window.onload=()=>document.querySelector("iframe").contentWindow.focus()</script></html>"""


def browser(target: str, *, private_app: bool = False) -> tuple[str, dict[str, Any]]:
    # Local app previews must not share the public browser's profile or proxy.
    if private_app:
        profile = "dqx-apps"
        proxy = [
            "--disable-background-networking",
            "--proxy-server=http://localhost:1",
            "--proxy-bypass-list=<-loopback>;*.localhost:18443",
        ]
    else:
        profile = "dqx-chromium"
        proxy = [
            "--proxy-server=http://localhost:18442",
            "--proxy-bypass-list=<-loopback>",
        ]
    return "apps/launch", {
        "executable": "chromium",
        "args": [
            f"--user-data-dir=/tmp/{profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-quic",
            *proxy,
            "--start-maximized",
            target,
        ],
        "wait_for_window_ms": 1800 if private_app else 1400,
    }


def action(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    kind = args["action"]
    if kind == "open_app":
        project = args["project"]
        if not re.fullmatch(SLUG, project):
            raise ValueError("Invalid project")
        return browser(f"http://{project}.localhost:18443/", private_app=True)
    if kind == "open_url":
        url = args["url"]
        parsed = urlsplit(url)
        if (
            not url.startswith("https://")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.port not in (None, 443)
        ):
            raise ValueError("Expected a public HTTPS URL")
        return browser(url)
    if kind == "launch" and args["app"] == "browser":
        return browser("about:blank")
    if kind == "launch":
        app = {"terminal": "xfce4-terminal", "files": "thunar"}[args["app"]]
        return "apps/launch", {
            "executable": app,
            "args": ["/work"] if app == "thunar" else [],
            "wait_for_window_ms": 600,
        }
    # A plain click can only resolve to a verified navigation in Display.
    fields = {
        "confirm_click": ("x", "y"),
        "double_click": ("x", "y"),
        "typing": ("text",),
        "press": ("key",),
        "hotkey": ("keys",),
        "scroll": ("dx", "dy"),
    }[kind]
    if kind == "confirm_click":
        kind = "click"
    data = {key: args[key] for key in fields}
    if "keys" in data:
        data["keys"] = [key.strip() for key in data["keys"].split("+")]
    if "text" in data and (
        not isinstance(data["text"], str) or len(data["text"]) > 4096
    ):
        raise ValueError("Text too long")
    if kind == "typing" and "\n" in data["text"]:
        # xdotool's literal LF is Ctrl+J in terminal editors. Send Return explicitly.
        lines = data["text"].replace("\r\n", "\n").split("\n")
        if len(lines) > 32:
            raise ValueError("Too many lines")
        events: list[dict[str, str]] = []
        for i, line in enumerate(lines):
            if i:
                events.append({"action_type": "PRESS", "key": "Enter"})
            if line:
                events.append({"action_type": "TYPING", "text": line})
        return "actions/batch", {"actions": events}
    return "actions", {"action_type": kind.upper(), **data}


class Display:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def capture(self, *, preview: bool = False) -> str:
        response = await self.client.get(
            "/v2/computer/screenshot",
            params={"format": "jpeg", "quality": 68} if preview else None,
        )
        image = response.raise_for_status().content
        if (
            not image.startswith(b"\xff\xd8" if preview else b"\x89PNG\r\n\x1a\n")
            or len(image) > 4_000_000
        ):
            raise ValueError("Invalid desktop image")
        mime = "jpeg" if preview else "png"
        return f"data:image/{mime};base64," + base64.b64encode(image).decode()

    async def _document(
        self, args: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | ToolOutcome:
        text = args["text"]
        if args["action"] == "preview":
            text = preview(text)
        else:
            if not isinstance(text, str) or not 0 < len(text) <= 65536:
                raise ValueError("Invalid HTML")
            # A meta refresh can navigate even with scripts disabled.
            if re.search(r"http-equiv|<base\b", text, re.IGNORECASE):
                return ToolOutcome(
                    "Remove redirects, http-equiv and base elements from the document.",
                    True,
                )
            text = (
                """<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'">"""
                + text
            )
        filename = f"/work/dqx-{uuid4().hex[:12]}.html"
        written = await self.client.post(
            "/v1/file/write",
            json={"file": filename, "content": text},
        )
        if not written.raise_for_status().json()["success"]:
            return ToolOutcome("Could not save the document.", True)
        return browser("file://" + filename)

    async def _prepare(
        self, args: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | ToolOutcome:
        if args["action"] == "click":
            try:
                target = await navigate(self.client, args["x"], args["y"])
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                return ToolOutcome(
                    "Cannot inspect this target. No input sent. Use open_url or look again.",
                    True,
                )
            if target is None:
                return ToolOutcome(
                    "No input sent. This is not a verified tab or public link. Prefer open_url. Only if necessary, use confirm_click with the visible control name and consequence.",
                    True,
                )
            args = target
        if args["action"] in ("preview", "present"):
            return await self._document(args)
        return action(args)

    async def perform(self, args: dict[str, Any]) -> ToolOutcome:
        if args.get("action") != "look":
            try:
                prepared = await self._prepare(args)
            except (KeyError, ValueError, TypeError, AttributeError):
                return ToolOutcome(
                    "Invalid action or missing fields. Inspect the tool schema.", True
                )
            if isinstance(prepared, ToolOutcome):
                return prepared
            path, payload = prepared
            if payload.get("key") == "\\" or "\\" in payload.get("keys", []):
                return ToolOutcome(
                    "Unsupported key. No input sent. Use Home, End, arrows or Ctrl+Home.",
                    True,
                )
            # A lost reply after dispatch has an unknown outcome. Let Runtime reconcile it.
            result = await self.client.post("/v2/computer/" + path, json=payload)
            if result.status_code in (400, 422):
                return ToolOutcome("Desktop rejected this action. Look again.", True)
            if (
                result.status_code == 503
                and b"Invalid key sequence" in result.content
                and path == "actions"
                and payload.get("action_type") in ("PRESS", "HOTKEY")
            ):
                return ToolOutcome(
                    "Unsupported key sequence. Look again and choose another key.", True
                )
            if not result.raise_for_status().json()["success"]:
                return ToolOutcome(
                    "Desktop action failed. Check the screen before continuing.", True
                )
            await asyncio.sleep(0.28)
        try:
            return ToolOutcome(await self.capture())
        except (httpx.HTTPError, ValueError):
            return ToolOutcome(
                "Screen unavailable. An action may have completed. Look again before acting.",
                True,
            )
