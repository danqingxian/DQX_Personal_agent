import asyncio
import gzip
import hashlib
import hmac
import json
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from dqx.harness import erase
from dqx.harness.fold import ZONE
from dqx.harness.memory import Memory
from dqx.harness.usage import Usage
from dqx.runtime.erase import InUse
from dqx.runtime.events import select
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Event,
    InteractionAlreadyAnswered,
    InvalidCommand,
    RequestIdConflict,
    ResourceMissing,
    TurnClosed,
)

from . import bots as directory
from . import feedback, groups, items, outbox, plans, rules, takeover
from .ag_ui import accept, field
from .channels.feishu import Feishu
from .cloud import Cloud
from .computers import Computers, LinkUnavailable
from .devices import Devices
from .errors import error
from .pages.routes import routes as page_routes
from .push import Push


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class WebClient(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        if _is_api(scope["path"]):
            raise HTTPException(404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return await super().get_response("index.html", scope)


# A phone may do everything the owner does by hand, except let something else in:
# a lost one that could would leave a way back after it is revoked.
_OWNER_ONLY = {("POST", "/api/devices/code"), ("POST", "/api/computers/pairing")}


class Bearer:
    def __init__(
        self,
        app: ASGIApp,
        digest: str,
        additional_digest: str | None = None,
        devices: Devices | None = None,
    ) -> None:
        self.app = app
        self.digests = (digest, additional_digest) if additional_digest else (digest,)
        self.devices = devices

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and _is_api(scope["path"])
            # The code in its body is the credential.
            and not (self.devices and scope["path"] == "/api/devices/claim")
        ):
            scheme, _, token = (
                Headers(scope=scope).get("authorization", "").partition(" ")
            )
            digest = hashlib.sha256(token.encode()).hexdigest()
            presented = bool(token) and scheme.lower() == "bearer"
            owner = presented and any(
                hmac.compare_digest(digest, known) for known in self.digests
            )
            device = (
                self.devices.who(digest)
                if self.devices and presented and not owner
                else None
            )
            if device and self.devices:
                if (scope["method"], scope["path"]) in _OWNER_ONLY:
                    await error(403, "owner_only", "Use the access token")(
                        scope, receive, send
                    )
                    return
                await self.devices.saw(device)
                scope.setdefault("state", {})["device"] = device
            elif not owner:
                await error(401, "unauthorized", "Invalid bearer token")(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


async def frames(
    runtime: Runtime,
    session: str,
    after: int,
    allowed: Callable[[], bool] = lambda: True,
) -> AsyncGenerator[str]:
    # Some proxies hold response headers until the first body bytes arrive.
    yield ": open\n\n"
    stream = runtime.subscribe(session, after)
    pending = asyncio.create_task(anext(stream))
    try:
        while True:
            done, _ = await asyncio.wait([pending], timeout=15)
            # A stream outlives the request that opened it, so taking a device back
            # has to end it here.
            if not allowed():
                return
            if not done:
                yield ": ping\n\n"
                continue
            frame = pending.result()
            prefix = (
                f"id: {frame.id}\nevent: event"
                if isinstance(frame, Event)
                else "event: delta"
            )
            yield f"{prefix}\ndata: {json.dumps(asdict(frame), ensure_ascii=False)}\n\n"
            pending = asyncio.create_task(anext(stream))
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()


def create_app(
    runtime: Runtime,
    token_sha256: str,
    web_dir: Path | None = None,
    *,
    bots: directory.Bots | None = None,
    feishu: Feishu | None = None,
    usage: Usage | None = None,
    models: list[str] | None = None,
    broker: Path | None = None,
    computers: Computers | None = None,
    cloud: Cloud | None = None,
    additional_digest: str | None = None,
    devices: Devices | None = None,
    push: Push | None = None,
) -> Starlette:
    assert isinstance(runtime.store, SQLiteStore)
    store = runtime.store
    memory = Memory(store, bots.main) if bots else Memory(store)
    meter = usage or Usage(store)

    def scope(request: Request) -> Memory:
        return Memory(store, request.query_params.get("bot", memory.bot))

    async def list_bots(request: Request) -> JSONResponse:
        if bots is None:
            return error(404, "not_found", "No bot directory")
        return JSONResponse(
            {"bots": await bots.all(), "main": bots.main, "models": models or []}
        )

    async def list_computers(request: Request) -> JSONResponse:
        if computers is None:
            return error(404, "not_found", "No computers")
        return JSONResponse({"computers": await computers.all()})

    async def computer_command(request: Request) -> Response:
        if computers is None:
            return error(404, "not_found", "No computers")
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return error(400, "invalid_request", "Invalid JSON")
        if not isinstance(body, dict):
            return error(400, "invalid_request", "Expected a JSON object")
        try:
            key = field(body, "request_id")
            if "computer" in request.path_params:
                device = request.path_params["computer"]
                return JSONResponse(await computers.revoke(key, device))
            # Each request opens a new code: codes never reach the event log.
            return JSONResponse(computers.pair())
        except LinkUnavailable:
            return error(503, "link_unavailable", "No relay is configured")
        except RequestIdConflict:
            return error(
                409,
                "request_id_conflict",
                "Request id already used for different input",
            )
        except ResourceMissing:
            return error(404, "not_found", "No such computer")
        except InvalidCommand:
            return error(400, "invalid_request", "Invalid command")

    def device_of(request: Request) -> str | None:
        return getattr(request.state, "device", None)

    async def device_routes(request: Request) -> JSONResponse:
        if not devices:
            return error(404, "not_found", "No such resource")
        me = device_of(request)
        name = request.url.path.rsplit("/", 1)[-1]
        try:
            if request.method == "GET":
                return JSONResponse(
                    {
                        "devices": await devices.listing(me),
                        "current": me,
                        "push_key": push.public if push else None,
                    }
                )
            if name == "code":
                return JSONResponse(devices.offer())
            if request.method == "DELETE" and name != "push":
                key = request.path_params["device"]
                if me and key != me:
                    return error(403, "owner_only", "Use the access token")
                await devices.revoke(key)
                return JSONResponse({"revoked": key})
            if name == "claim":
                body = await request.json()
                if not isinstance(body, dict):
                    raise InvalidCommand
                return JSONResponse(
                    await devices.claim(body.get("code"), body.get("name")),
                    headers={"Cache-Control": "no-store"},
                )
            if not push or not me:
                return error(409, "device_required", "Pair this browser first")
            if request.method == "DELETE":
                await push.unsubscribe(me)
                return JSONResponse({"push": False})
            if request.method == "POST":
                return JSONResponse({"sent": await push.knock(me)})
            body = await request.json()
            if not isinstance(body, dict):
                raise InvalidCommand
            await push.subscribe(
                me, body.get("endpoint"), request.headers.get("origin")
            )
            return JSONResponse({"push": True})
        except ResourceMissing:
            return error(404, "not_found", "No such device, or the code has closed")
        except (InvalidCommand, json.JSONDecodeError, UnicodeDecodeError):
            return error(400, "invalid_request", "Invalid request")

    async def memories(request: Request) -> JSONResponse:
        return JSONResponse({"memories": await scope(request).list()})

    async def notice_rules(request: Request) -> JSONResponse:
        session = request.query_params.get("session", "main")

        def read(db: sqlite3.Connection) -> dict[str, Any]:
            return {
                "rules": asdict(rules.current(db)),
                "timezone": ZONE.key,
                "sources": rules.sources(db, session, store.clock.now()),
            }

        return JSONResponse(await store.transaction(read, read=True))

    async def erasure(request: Request) -> JSONResponse:
        try:
            found = await erase.preview(
                store, scope(request).bot, request.path_params["id"]
            )
        except ResourceMissing:
            return error(404, "not_found", "No such memory")
        return JSONResponse(found)

    async def get_usage(request: Request) -> JSONResponse:
        now = datetime.fromtimestamp(store.clock.now(), UTC)
        day = request.query_params.get("day", now.date().isoformat())
        try:
            parsed = date.fromisoformat(day)
            if parsed.isoformat() != day:
                raise ValueError
        except ValueError:
            return error(400, "invalid_request", "Expected YYYY-MM-DD")
        start = (parsed - date(1970, 1, 1)).days * 86400
        return JSONResponse(
            {"day": day, "limit_usd": meter.daily_usd, **await meter.daily(start)}
        )

    async def management(
        request: Request, body: dict[str, Any], key: str
    ) -> Response | None:
        params = request.path_params
        name = request.url.path.rsplit("/", 1)[-1]
        if "handoff" in params:
            return JSONResponse(
                await takeover.live(store, params["handoff"], body, token_sha256)
            )
        if "thread" in params and request.method == "PUT":
            if not bots:
                raise ResourceMissing
            return JSONResponse(
                await bots.assign(
                    params["session"], params["thread"], key, field(body, "bot")
                )
            )
        if name in ("group", "messages") and "session" in params:
            if not bots:
                raise ResourceMissing
            if name == "group":
                return JSONResponse(
                    await groups.configure(
                        store,
                        params["session"],
                        key,
                        request.method == "POST",
                        body.get("members", []),
                        field(body, "default"),
                    )
                )
            accepted = await groups.post(
                store, params["session"], key, field(body, "input")
            )
            runtime.wake()
            return JSONResponse(accepted)
        if request.url.path == "/api/notifications/rules":
            patch = body.get("rules")
            if not isinstance(patch, dict):
                raise InvalidCommand
            return JSONResponse({"rules": await rules.change(store, key, patch)})
        if request.url.path == "/api/memories":
            target = request.query_params.get("bot", "shared")
            if target != "shared" and (
                not bots or not any(b["name"] == target for b in await bots.all())
            ):
                raise ResourceMissing
            return JSONResponse(
                {
                    "memory": await Memory(store, target).add(
                        key, field(body, "kind"), field(body, "text")
                    )
                }
            )
        if request.url.path == "/api/bots" or "bot" in params:
            if not bots:
                raise ResourceMissing
            patch = {} if request.method == "DELETE" else body.get("bot")
            if not isinstance(patch, dict):
                raise InvalidCommand
            bot_name = params.get("bot") or field(patch, "name")
            return JSONResponse(await bots.change(request.method, key, bot_name, patch))
        return None

    async def resource(
        request: Request, body: dict[str, Any], key: str
    ) -> Response | None:
        """The owner's changes to items, notices and memories."""
        params = request.path_params
        name = request.url.path.rsplit("/", 1)[-1]
        if "wake" in params:
            return JSONResponse(
                await items.stop_wake(
                    store,
                    params["session"],
                    params["wake"],
                    field(body, "kind"),
                    key,
                )
            )
        if "notification" in params:
            return JSONResponse(
                await feedback.react(
                    memory, params["notification"], key, field(body, "reaction")
                )
            )
        if "item" in params:
            action = "edit" if request.method == "PATCH" else name
            return JSONResponse(
                {"item": await items.owner(store, params["item"], action, key, body)}
            )
        if name == "erase":
            also = body.get("also", [])
            if not isinstance(also, list):
                raise InvalidCommand
            return JSONResponse(
                await erase.run(store, scope(request).bot, params["id"], key, also)
            )
        if request.method in {"PATCH", "DELETE"}:
            text = field(body, "text") if request.method == "PATCH" else None
            return JSONResponse(
                {"memory": await scope(request).edit(params["id"], key, text)}
            )
        return None

    async def command(request: Request) -> Response:
        params = request.path_params
        name = request.url.path.rsplit("/", 1)[-1]
        try:
            if "handoff" in params and request.method == "GET":
                return JSONResponse(
                    await takeover.live(store, params["handoff"], None, token_sha256),
                    headers={"Cache-Control": "no-store"},
                )
            try:
                body = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                return error(400, "invalid_request", "Invalid JSON")
            if not isinstance(body, dict):
                return error(400, "invalid_request", "Expected a JSON object")

            if request.url.path == "/api/channels/feishu/events":
                if not feishu:
                    raise ResourceMissing
                return JSONResponse(await feishu.receive(runtime, body))
            if request.url.path == "/api/ag-ui":
                return StreamingResponse(
                    await accept(runtime, body),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            key = field(body, "request_id")
            if managed := await management(request, body, key):
                return managed
            if changed := await resource(request, body, key):
                return changed
            match name:
                case "turns":
                    turn, created = await runtime.submit(
                        params["session"], params["thread"], key, field(body, "input")
                    )
                    response: dict[str, object] = {"turn": asdict(turn)}
                    if turn.request_id != key:
                        response["converted"] = "steer"
                    return JSONResponse(response, 201 if created else 200)
                case "steer":
                    receipt = await runtime.steer(
                        params["turn"], key, field(body, "text")
                    )
                case "cancel":
                    receipt = await runtime.cancel(params["turn"], key)
                case "respond":
                    answer = body.get("answer")
                    if not isinstance(answer, dict):
                        return error(
                            400, "invalid_request", "Expected an answer object"
                        )
                    receipt = await runtime.respond(params["id"], key, answer)
                case _:
                    raise ResourceMissing(name)
            return JSONResponse(receipt)
        except PermissionError:
            return error(403, "forbidden", "Channel identity mismatch")
        except OSError:
            return error(
                503, "unavailable", "Service unavailable. Check state before retrying"
            )
        except directory.Conflict:
            return error(409, "bot_conflict", "Duplicate or bound bot")
        except feedback.Conflict:
            return error(409, "feedback_conflict", "Already received feedback")
        except items.WakeConflict:
            return error(409, "wake_conflict", "Already stopped or belongs to an item")
        except items.Conflict:
            return error(409, "item_conflict", "Refresh the item and retry")
        except RequestIdConflict:
            return error(
                409,
                "request_id_conflict",
                "Request id already used for different input",
            )
        except InteractionAlreadyAnswered:
            return error(409, "interaction_already_answered", "Interaction is closed")
        except InUse:
            return error(
                409, "memory_in_use", "A reply that uses it is still open. Retry after"
            )
        except TurnClosed:
            return error(409, "turn_closed", "Turn is closed")
        except ResourceMissing:
            return error(404, "not_found", "No such resource")
        except InvalidCommand:
            return error(400, "invalid_request", "Invalid command or answer")

    async def get_items(request: Request) -> JSONResponse:
        if "item" in request.path_params:
            try:
                key = request.path_params["item"]
                item, plan = await store.transaction(
                    lambda db: (items.get(db, key), plans.get(db, key)), read=True
                )
            except ResourceMissing:
                return error(404, "not_found", "Unknown item")
            return JSONResponse({"item": item} | ({"plan": plan} if plan else {}))
        session = request.path_params["session"]
        rows = await store.transaction(
            lambda db: [
                items.unpack(row)
                for row in db.execute(
                    "SELECT * FROM items WHERE session=? ORDER BY rowid", (session,)
                )
            ],
            read=True,
        )
        return JSONResponse({"items": rows})

    async def listing(request: Request) -> JSONResponse:
        session = request.path_params["session"]
        return JSONResponse(
            {
                "threads": await store.transaction(
                    lambda db: groups.threads(db, session), read=True
                )
                if bots
                else []
            }
        )

    async def frame(request: Request) -> JSONResponse:
        params = request.path_params

        def read(db: sqlite3.Connection) -> str | None:
            row = select(
                db,
                "message.committed",
                session=params["session"],
                after_id=params["event"] - 1,
            ).fetchone()
            if row and row["id"] == params["event"]:
                blocks = json.loads(row["data"])["content"]
                if params["index"] < len(blocks):
                    block = blocks[params["index"]]
                    if block["type"] == "tool_result" and block["content"].startswith(
                        "data:image/png;base64,"
                    ):
                        return str(block["content"])
            return None

        if params["event"] > 2**63 - 1:
            return error(404, "not_found", "No such frame")
        image = await store.transaction(read, read=True)
        if image is None:
            return error(404, "not_found", "No such frame")
        return JSONResponse({"image": image}, headers={"Cache-Control": "no-store"})

    async def snapshot(request: Request) -> Response:
        session = request.path_params["session"]
        snap = await runtime.snapshot(session)
        history = await store.events_after(session, 0)
        data = asdict(snap)
        if request.query_params.get("media") == "deferred":
            # Only the wire projection is changed. The same event id and block
            # index retrieve the original image after the user expands a step.
            for message in data["messages"]:
                for i, block in enumerate(message["content"]):
                    if block["type"] == "tool_result" and block["content"].startswith(
                        "data:image/png;base64,"
                    ):
                        block["content"] = f"dqx-frame:{message['id']}:{i}"
        response = JSONResponse(
            data
            | items.snapshot(history, snap.cursor)
            | {
                "bots": await bots.all() if bots else [],
                "threads": await store.transaction(
                    lambda db: groups.threads(db, session), read=True
                )
                if bots
                else [],
                "group": next(
                    (
                        e.data["group"]
                        for e in reversed(history)
                        if e.id <= snap.cursor and e.type == "group.updated"
                    ),
                    None,
                ),
                "timeline": [
                    e.data
                    for e in history
                    if e.id <= snap.cursor and e.type == "group.message"
                ],
                "notifications": outbox.notifications(history, snap.cursor),
                "compactions": [
                    {"id": e.id, "thread": e.thread, "turn": e.turn, "at": e.at}
                    | {k: e.data[k] for k in ("summary", "tainted")}
                    for e in history
                    if e.id <= snap.cursor and e.type == "context.compacted"
                ],
            }
        )

        response.headers["Cache-Control"] = "no-store"
        if (
            "gzip" in request.headers.get("accept-encoding", "").lower().split(", ")
            and len(response.body) > 8192
        ):
            compressed = await asyncio.to_thread(
                gzip.compress, bytes(response.body), compresslevel=2
            )
            return Response(
                compressed,
                media_type="application/json",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Encoding": "gzip",
                    "Vary": "Accept-Encoding",
                },
            )
        return response

    async def events(request: Request) -> StreamingResponse | JSONResponse:
        cursor = request.headers.get(
            "last-event-id", request.query_params.get("after", "0")
        )
        if (
            not cursor.isascii()
            or not cursor.isdecimal()
            or len(cursor) > 19
            or int(cursor) >= 2**63
        ):
            return error(400, "invalid_request", "Invalid cursor")
        me = device_of(request)
        return StreamingResponse(
            frames(
                runtime,
                request.path_params["session"],
                int(cursor),
                lambda: not (devices and me) or devices.active(me),
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def missing(request: Request, exc: Exception) -> JSONResponse:
        return error(404, "not_found", "No such resource")

    async def internal(request: Request, exc: Exception) -> JSONResponse:
        return error(500, "internal", "Request failed")

    tools, pages = page_routes(runtime, bots, broker)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        if pages:
            await pages.close()

    path = "/api/sessions/{session}"
    app = Starlette(
        lifespan=lifespan,
        routes=[
            *(cloud.routes(runtime) if cloud else []),
            *tools,
            Route(path + "/threads", listing),
            Route(path + "/threads/{thread}", command, methods=["PUT"]),
            Route(path + "/group", command, methods=["POST", "PUT"]),
            Route(path + "/group/messages", command, methods=["POST"]),
            Route(path + "/items", get_items),
            Route(path + "/wakes/{wake}/stop", command, methods=["POST"]),
            Route("/api/items/{item}", get_items),
            Route("/api/items/{item}", command, methods=["PATCH"]),
            *[
                Route("/api/items/{item}/" + action, command, methods=["POST"])
                for action in ("pause", "resume", "close", "reschedule")
            ],
            Route("/api/notifications/rules", notice_rules),
            Route("/api/notifications/rules", command, methods=["PATCH"]),
            Route(
                "/api/notifications/{notification}/feedback", command, methods=["POST"]
            ),
            Route("/api/channels/feishu/events", command, methods=["POST"]),
            Route("/api/ag-ui", command, methods=["POST"]),
            Route("/api/browser/{handoff}", command, methods=["GET", "POST"]),
            Route("/api/computers", list_computers),
            Route("/api/computers/pairing", computer_command, methods=["POST"]),
            Route("/api/computers/{computer}", computer_command, methods=["DELETE"]),
            Route("/api/devices", device_routes),
            Route("/api/devices/code", device_routes, methods=["POST"]),
            Route("/api/devices/claim", device_routes, methods=["POST"]),
            Route(
                "/api/devices/push", device_routes, methods=["PUT", "POST", "DELETE"]
            ),
            Route("/api/devices/{device}", device_routes, methods=["DELETE"]),
            Route("/api/bots", list_bots),
            Route("/api/bots", command, methods=["POST"]),
            Route("/api/bots/{bot}", command, methods=["PATCH", "DELETE"]),
            Route("/api/memories", command, methods=["POST"]),
            Route("/api/memories", memories),
            Route("/api/memories/{id}", command, methods=["PATCH", "DELETE"]),
            Route("/api/memories/{id}/erase", erasure),
            Route("/api/memories/{id}/erase", command, methods=["POST"]),
            Route("/api/usage", get_usage),
            Route(path + "/threads/{thread}/turns", command, methods=["POST"]),
            Route("/api/turns/{turn}/steer", command, methods=["POST"]),
            Route("/api/turns/{turn}/cancel", command, methods=["POST"]),
            Route("/api/interactions/{id}/respond", command, methods=["POST"]),
            Route(path + "/snapshot", snapshot),
            Route(path + "/frames/{event:int}/{index:int}", frame),
            Route(path + "/events", events),
        ],
        middleware=[
            Middleware(
                Bearer,
                digest=token_sha256,
                additional_digest=additional_digest,
                devices=devices,
            )
        ],
        exception_handlers={404: missing, 500: internal},
    )
    if web_dir is not None:
        # Only compress the static frontend here. Buffering live events would
        # delay streamed replies and the first observable desktop action.
        app.mount(
            "/",
            GZipMiddleware(
                WebClient(directory=web_dir, check_dir=False),
                minimum_size=4096,
                compresslevel=4,
            ),
        )
    return app
