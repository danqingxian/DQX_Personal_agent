"""Single-owner cloud desktop. Only the owner's main conversation may drive it."""

import asyncio
import hashlib
import json
import secrets
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed

from dqx.hands.cloud import Display
from dqx.harness.fold import is_screenshot
from dqx.runtime.events import select
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import RequestIdConflict, Run, ToolCall

from .commands import command, emit

SESSION = "_cloud_desktop"
SIGNAL = "desktop:owner"
Data = dict[str, Any]


def _ready(
    events: Iterable[tuple[str, Data]], *, needs_screen: bool, before: str | None = None
) -> bool:
    """Use only events since handback. A sibling look cannot authorize input
    proposed in the same reply, even if that input later goes through approval."""
    looks: set[str] = set()
    ready = False
    for kind, data in events:
        if kind == "turn.queued":
            # A fresh turn can work on a named project without a focused window.
            if not needs_screen:
                return True
        elif kind == "tool.requested":
            if data["execution_id"] == before:
                return ready
            if (
                data["name"] == "cloud_desktop"
                and data["arguments"].get("action") == "look"
            ):
                looks.add(data["execution_id"])
        elif (
            kind == "tool.result"
            and data["execution_id"] in looks
            and data["state"] == "SUCCEEDED"
            and is_screenshot("cloud_desktop", data["result"]["content"])
        ):
            ready = True
        if ready and before is None:
            return True
    return False


def control(db: sqlite3.Connection) -> Data:
    row = select(db, "desktop.control", session=SESSION, latest=True).fetchone()
    return (
        {"owner": json.loads(row["data"])["owner"], "revision": row["id"]}
        if row
        else {"owner": "dqx", "revision": 0}
    )


class Cloud:
    def __init__(
        self,
        store: SQLiteStore,
        display: Display,
        socket: Path,
    ) -> None:
        self.store = store
        self.display = display
        self.socket = socket
        self.lock = asyncio.Lock()
        self.tickets: dict[str, tuple[int, float]] = {}
        self.connection: asyncio.Task[None] | None = None

    async def state(self) -> Data:
        return await self.store.transaction(control, read=True)

    async def switch(
        self, runtime: Runtime, request_id: str, revision: int, owner: str
    ) -> Data:
        now = self.store.clock.now()

        def apply(db: sqlite3.Connection) -> Data:
            def write() -> int:
                current = control(db)
                if revision != current["revision"] or owner == current["owner"]:
                    raise RequestIdConflict()
                return emit(
                    db, SESSION, "main", "desktop.control", {"owner": owner}, now
                )

            command(
                db,
                SESSION,
                request_id,
                {"owner": owner, "revision": revision},
                now,
                write,
            )
            return control(db)

        async with self.lock:
            state = await self.store.transaction(apply)
            if state["owner"] == "dqx":
                self.tickets.clear()
                if self.connection:
                    self.connection.cancel()
                    await asyncio.gather(self.connection, return_exceptions=True)
                await runtime.signal(SIGNAL)
            return state

    async def can_act(
        self, call: ToolCall, revision: int, *, needs_screen: bool
    ) -> bool:
        # Approval can resume in a fresh process. Check the durable proposal.
        def check(db: sqlite3.Connection) -> bool:
            rows = select(
                db,
                "turn.queued",
                "tool.requested",
                "tool.result",
                turn=call.turn,
                after_id=revision,
            )
            return _ready(
                ((row["type"], json.loads(row["data"])) for row in rows),
                needs_screen=needs_screen,
                before=call.execution_id,
            )

        return await self.store.transaction(check, read=True)

    async def checkpoint(self, run: Run) -> str:
        while True:
            state = await self.state()
            if state["owner"] == "dqx":
                events = (
                    (e.type, e.data)
                    for e in run.history()
                    if e.turn == run.turn.id and e.id > state["revision"]
                )
                if _ready(events, needs_screen=False):
                    return ""
                return " Control returned to you. Call cloud_desktop with action=look now. Continue the original task from the NEW screen. Keep any changes the owner made."
            if await run.wait(SIGNAL, self.store.clock.now() + 43200):
                return ""

    def routes(self, runtime: Runtime) -> list[Route | WebSocketRoute]:
        async def view(request: Request) -> JSONResponse:
            try:
                state = await self.state()
                if request.query_params.get("screen") == "1":
                    image = await self.display.capture(preview=True)
                    state["frame"] = hashlib.sha256(image.encode()).hexdigest()
                    if state["frame"] != request.query_params.get("seen"):
                        state["image"] = image
                return JSONResponse(state, headers={"Cache-Control": "no-store"})
            except (httpx.HTTPError, ValueError):
                return JSONResponse({"error": "desktop offline"}, 503)

        async def change(request: Request) -> JSONResponse:
            try:
                data = await request.json()
                if not isinstance(data, dict) or type(data.get("revision")) is not int:
                    raise ValueError
                if (
                    data.get("owner") not in ("user", "dqx")
                    or not isinstance(data.get("request_id"), str)
                    or not 1 <= len(data["request_id"]) <= 128
                ):
                    raise ValueError
                state = await self.switch(
                    runtime, data["request_id"], data["revision"], data["owner"]
                )
                return JSONResponse(state)
            except ValueError:
                return JSONResponse({"error": "bad request"}, 400)
            except RequestIdConflict:
                return JSONResponse({"error": "stale desktop"}, 409)

        async def ticket(request: Request) -> JSONResponse:
            async with self.lock:
                state = await self.state()
                if state["owner"] != "user":
                    return JSONResponse({"error": "take over first"}, 409)
                now = self.store.clock.now()
                self.tickets = {k: v for k, v in self.tickets.items() if v[1] > now}
                key = secrets.token_urlsafe(24)
                self.tickets[key] = (state["revision"], now + 15)
                return JSONResponse(
                    {"ticket": key}, headers={"Cache-Control": "no-store"}
                )

        return [
            Route("/api/desktop", view),
            Route("/api/desktop/control", change, methods=["POST"]),
            Route("/api/desktop/ticket", ticket, methods=["POST"]),
            WebSocketRoute("/api/desktop/live", self.live),
        ]

    async def live(self, ws: WebSocket) -> None:
        # Browser WebSockets cannot set a bearer header. Redeem a one-use, epoch-bound ticket.
        async with self.lock:
            ticket = self.tickets.pop(ws.query_params.get("ticket", ""), None)
            state = await self.state()
            if (
                not ticket
                or ticket[1] <= self.store.clock.now()
                or ticket[0] != state["revision"]
                or state["owner"] != "user"
                or self.connection
                and not self.connection.done()
            ):
                await ws.close(code=1008)
                return
            await ws.accept(
                subprotocol="binary" if "binary" in ws.scope["subprotocols"] else None
            )
            task = asyncio.create_task(self.pipe(ws))
            self.connection = task
        try:
            await task
        except (
            WebSocketDisconnect,
            ConnectionClosed,
            OSError,
            TimeoutError,
            asyncio.CancelledError,
        ):
            pass
        finally:
            if self.connection is task:
                self.connection = None
            if ws.client_state.name == "CONNECTED":
                await ws.close()

    async def pipe(self, ws: WebSocket) -> None:
        async with unix_connect(
            str(self.socket),
            uri="ws://localhost/websockify",
            open_timeout=5,
            close_timeout=1,
            proxy=None,
            max_size=8 * 1024 * 1024,
        ) as server:

            async def receive() -> None:
                while True:
                    await server.send(await ws.receive_bytes())

            async def send() -> None:
                async for packet in server:
                    if isinstance(packet, bytes):
                        await ws.send_bytes(packet)

            tasks = [asyncio.create_task(receive()), asyncio.create_task(send())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for worker in tasks:
                    worker.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
