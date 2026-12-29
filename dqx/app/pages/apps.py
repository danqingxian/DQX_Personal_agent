"""Owner-side bridge. Instance identities never come from embedded applications."""

import asyncio
import json
import sqlite3
from hashlib import sha256

from starlette.requests import Request
from starlette.responses import Response

from dqx.app import items
from dqx.runtime.events import emit, select
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import ResourceMissing

from . import page, spaces
from . import records as rec
from .compose import Data, InvalidPage, string


async def frame(request: Request) -> Response:
    kind = request.path_params["kind"]
    if kind not in {d["id"] for d in spaces.catalog()}:
        return Response(status_code=404)
    return await asyncio.to_thread(spaces.frame, kind)


async def handle(store: SQLiteStore, path: list[str], body: Data | None = None) -> Data:
    def apply(db: sqlite3.Connection) -> Data:
        now = store.clock.now()
        match path:
            case [] if body is None:
                return {"catalog": spaces.catalog(), "instances": spaces.instances(db)}
            case [] if body is not None:
                rid = string(body.get("request_id"), 128)
                kind = string(body.get("kind"), 48)
                title = string(body.get("title", ""), 60, blank=True)

                def create() -> int:
                    instance = spaces.create(db, kind, title, now)
                    return emit(
                        db, "_spaces", instance["id"], "space.created", instance, now
                    )

                return command(
                    db, "_spaces", rid, {"kind": kind, "title": title}, now, create
                )
            case [key] if body is None:
                return spaces.load(db, key)
            case [key, "view"] if body is None:
                return spaces.view(db, key)
            case [key, "summary", *part] if body is None and len(part) <= 1:
                observed = spaces.snapshot(
                    db, key, string(part[0], 180) if part else ""
                )
                return {
                    "name": observed.title,
                    "text": observed.text,
                    "truncated": observed.truncated,
                }
            case [key] if body is not None:
                version, value = body.get("version"), body.get("value")
                if type(version) is not int or not isinstance(value, dict):
                    raise ValueError("Invalid record")
                rid = string(body.get("request_id"), 128)
                digest = sha256(
                    json.dumps([key, version, value], sort_keys=True).encode()
                ).hexdigest()

                def save() -> int:
                    result = spaces.save(db, key, version, value, now)
                    return emit(db, "_spaces", key, "space.saved", result, now)

                return command(db, "_spaces", rid, {"save": digest}, now, save)
        raise ResourceMissing

    return await store.transaction(apply, read=body is None)


def selected(item: Data, identifier: object) -> Data:
    if not item["state"]["archived"]:
        for source in item["state"]["sources"]:
            if source["id"] == identifier:
                return source
    raise InvalidPage("这份资料已经移除，或这件事已归档。")


def prepared(db: sqlite3.Connection, item: Data, identifier: object) -> Data:
    source = selected(item, identifier)
    if source["type"] != "space":
        raise InvalidPage("只支持存回已选的记录。")
    key = source["instance"]
    targets = spaces.destinations(db, key)
    kind = next(entry["kind"] for entry in spaces.instances(db) if entry["id"] == key)
    if "row" in source:
        targets["targets"] = [
            t
            for t in targets["targets"]
            if kind == "travel-journal" and t["id"] == source["row"]
        ]
    history = [
        json.loads(row["data"])
        for row in select(
            db,
            "page.appended",
            session=rec.SESSION,
            match=("source", source["id"]),
            recent=12,
        )
    ]
    return {**targets, "kind": kind, "history": history}


async def append(store: SQLiteStore, key: str, body: Data) -> Data:
    rid = string(body.get("request_id"), 128)
    digest = sha256(json.dumps([key, body], sort_keys=True).encode()).hexdigest()

    def commit(db: sqlite3.Connection) -> Data:
        now = store.clock.now()

        def apply() -> int:
            item = rec.get(db, key)
            if (
                type(body.get("revision")) is not int
                or item["revision"] != body["revision"]
            ):
                raise items.Conflict
            source = selected(item, body.get("source"))
            previews = prepared(db, item, source["id"])
            target = string(body.get("target"), 180)
            if previews["version"] != body.get("version"):
                raise spaces.Conflict
            if not any(t["id"] == target for t in previews["targets"]):
                raise InvalidPage("请从这次选择的范围里选一个位置。")
            row = string(body.get("row"), 96)
            if row not in page.index(page.view(item["state"])):
                raise InvalidPage("请从这页选择一条记录。")
            result = spaces.append(
                db,
                source["instance"],
                body["version"],
                target,
                string(body.get("label"), 120, blank=True),
                string(body.get("text"), 4000, blank=True),
                now,
            )
            return rec.event(
                db,
                item,
                "page.appended",
                now,
                source=source["id"],
                row=row,
                target=target,
                at=now,
                **result,
            )

        return command(db, rec.SESSION, rid, {"append": digest}, now, apply)

    return await store.transaction(commit)
