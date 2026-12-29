"""Page operations for the HTTP interface."""

import asyncio
import secrets
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from dqx.app import bots, items
from dqx.app.errors import error
from dqx.app.sources import SourceError
from dqx.runtime.runtime import Runtime
from dqx.runtime.types import RequestIdConflict, ResourceMissing

from . import (
    apps,
    files,
    handoff,
    jobs,
    kit,
    library,
    methods,
    nuphos,
    observer,
    postcard,
    spaces,
    split,
    templates,
)
from . import records as rec
from .compose import Data, InvalidPage, string
from .computer import Computer
from .materials import Materials


def routes(
    runtime: Runtime, directory: bots.Bots | None, broker: Path | None
) -> tuple[list[Route], "Pages | None"]:
    if directory is None:
        return [], None
    pages = Pages(
        library.Library(directory.store, runtime, directory.main),
        directory,
        broker,
    )
    return [
        Route("/spaces/{kind}", apps.frame),
        *[
            Route("/api/" + path, pages.handle, methods=methods.split())
            for path, methods in (
                ("pages", "GET POST"),
                ("pages/{id}", "POST"),
                ("pages/{id}/history", "GET"),
                ("pages/{id}/recipe", "GET"),
                ("pages/{id}/destinations/{source}", "GET"),
                *(
                    (f"pages/{{id}}/{op}", "POST")
                    for op in ("split", "handoff", "postcard", "pick", "append")
                ),
                ("files", "GET POST"),
                ("files/{ref}", "PUT DELETE"),
                ("jobs", "GET POST"),
                ("jobs/{id}", "GET POST"),
                ("computer", "GET POST"),
                ("samples", "POST"),
                ("samples/check", "POST"),
                ("methods", "GET POST"),
                ("methods/suggest", "POST"),
                ("kits", "GET"),
                *(
                    (f"kits/{op}", "POST")
                    for op in ("draft", "preview", "export", "install")
                ),
                ("templates", "GET"),
                ("templates/preview", "POST"),
                ("templates/install", "POST"),
                ("spaces", "GET POST"),
                ("spaces/{id}", "GET POST"),
                ("spaces/{id}/view", "GET"),
                ("spaces/{id}/summary", "GET"),
                ("spaces/{id}/summary/{row}", "GET"),
            )
        ],
    ], pages


class Pages:
    def __init__(
        self, lib: library.Library, directory: bots.Bots, broker: Path | None
    ) -> None:
        self.lib = lib
        self.templates = templates.Templates(directory)
        self.kits = kit.Kits(directory)
        self.materials = Materials(lib.store)
        self.samples: dict[str, Data] = {}
        self.engineers = jobs.Jobs(lib.store)
        self.computer = Computer(broker)
        self.ready: asyncio.Task[None] | None = None

    async def close(self) -> None:
        if self.ready is not None:
            await self.engineers.close()
        await self.computer.aclose()

    async def _engineers(self) -> jobs.Jobs:
        # Created with the first request: recovery needs the running loop.
        if self.ready is None:
            self.ready = asyncio.create_task(self.engineers.setup())
        await asyncio.shield(self.ready)
        return self.engineers

    async def handle(self, request: Request) -> Response:
        path = request.url.path.removeprefix("/api/").split("/")
        try:
            if request.method in ("GET", "HEAD"):
                return await self.read(path)
            body = await request.json()
            if not isinstance(body, dict):
                return error(400, "invalid_request", "请提交 JSON 对象。")
            if (
                path[0] in {"files", "spaces"}
                or path == ["methods"]
                or path[-1] == "install"
                or (path[0] == "pages" and (len(path) <= 2 or path[-1] == "append"))
            ):
                key = body.get("request_id")
                if not isinstance(key, str) or not key.strip():
                    return error(400, "invalid_request", "请提供请求编号。")
            if path[0] == "files":
                return JSONResponse(
                    await files.change(
                        self.lib.store,
                        request.method,
                        request.path_params.get("ref"),
                        body,
                    )
                )
            return await self.write(path, body)
        except (InvalidPage, SourceError, nuphos.BundleError) as exc:
            return error(422, "invalid_request", str(exc))
        except (items.Conflict, spaces.Conflict):
            return error(409, "item_conflict", "内容已更新，请刷新后重试。")
        except RequestIdConflict:
            return error(409, "request_id_conflict", "请求编号已用于不同内容。")
        except ResourceMissing:
            return error(404, "not_found", "找不到这份内容。")
        except (ValueError, RecursionError, OverflowError):
            return error(400, "invalid_request", "请检查请求格式。")

    async def read(self, path: list[str]) -> Response:
        match path:
            case ["jobs", *key] if len(key) <= 1:
                return JSONResponse(await (await self._engineers()).read(*key))
            case ["computer"]:
                return JSONResponse(self.computer.info())
            case ["kits"]:
                return JSONResponse(await self.kits.library())
            case ["methods"]:
                return JSONResponse(
                    await self.lib.store.transaction(methods.library, read=True)
                )
            case ["pages", key, "destinations", source]:
                return JSONResponse(
                    await self.lib.store.transaction(
                        lambda db: apps.prepared(db, rec.get(db, key), source),
                        read=True,
                    )
                )
            case ["templates"]:
                return JSONResponse(
                    {"templates": await asyncio.to_thread(nuphos.catalog)}
                )
            case ["spaces", *tail]:
                return JSONResponse(await apps.handle(self.lib.store, tail))
            case ["pages"]:
                return JSONResponse(await self.lib.snapshot())
            case ["files"]:
                return JSONResponse(
                    {
                        "files": await self.lib.store.transaction(
                            files.listing, read=True
                        )
                    }
                )
            case ["pages", key, "history"]:
                editions = await self.lib.store.transaction(
                    lambda db: rec.editions(db, key), read=True
                )
                return JSONResponse({"editions": editions})
            case ["pages", key, "recipe"]:
                project = await self.lib.store.transaction(
                    lambda db: rec.project(
                        db, rec.get(db, key), self.lib.store.clock.now()
                    ),
                    read=True,
                )
                return JSONResponse(library.method(project))
        raise ResourceMissing

    async def _computer(self, body: Data) -> Data:
        if body.get("action") == "snapshot":
            item = await self.lib.store.transaction(
                lambda db: rec.get(db, string(body.get("id"), 64)), read=True
            )
            if (
                type(body.get("revision")) is not int
                or body["revision"] != item["revision"]
            ):
                raise items.Conflict
            source = apps.selected(item, body.get("source"))
            return await self.computer.open_snapshot(
                source["name"][:255], source["text"]
            )
        if body.get("action") == "extract":
            return await self.computer.extract(
                string(body.get("session"), 80), body.get("version", 0)
            )
        return await self.computer.run(body)

    def _sample(self, body: Data) -> Data | None:
        key = body.get("stamp")
        if isinstance(key, str) and (sample := self.samples.get(key)):
            if sample["at"] >= self.lib.store.clock.now() - 900:
                return sample
            del self.samples[key]
        return None

    async def write(self, path: list[str], body: Data) -> Response:
        match path:
            case ["jobs", *key] if len(key) <= 1:
                act = (await self._engineers()).act
                return JSONResponse(await act(key[0] if key else "", body))
            case ["computer"]:
                return JSONResponse(await self._computer(body))
            case ["methods"]:
                return JSONResponse(await methods.act(self.lib.store, body))
            case ["methods", "suggest"]:
                goal = string(body.get("goal"), 5000, blank=True)
                return JSONResponse(
                    await self.lib.store.transaction(
                        lambda db: methods.suggest(db, goal), read=True
                    )
                )
            case ["pages", key, "split"]:
                item = await self.lib.store.transaction(
                    lambda db: rec.get(db, key), read=True
                )
                return JSONResponse(await asyncio.to_thread(split.workbook, item, body))
            case ["pages", key, "handoff"]:
                item = await self.lib.store.transaction(
                    lambda db: rec.get(db, key), read=True
                )
                return JSONResponse(await asyncio.to_thread(handoff.build, item, body))
            case ["pages", key, "append"]:
                return JSONResponse(await apps.append(self.lib.store, key, body))
            case ["kits", action]:
                if action != "install":
                    body.pop("request_id", None)
                return JSONResponse(await self.kits.act(action, body))
            case ["templates", "preview"]:
                return JSONResponse(await self.templates.preview(body))
            case ["templates", "install"]:
                return JSONResponse(await self.templates.install(body))
            case ["spaces", *tail]:
                return JSONResponse(await apps.handle(self.lib.store, tail, body))
            case ["samples"]:
                source = await self.materials.preview(body.get("source"))
                stamp = secrets.token_urlsafe(24)
                at = self.lib.store.clock.now()
                if len(self.samples) >= 10:
                    del self.samples[next(iter(self.samples))]
                self.samples[stamp] = {
                    "at": at,
                    "source": source,
                    "selection": body["source"],
                }
                return JSONResponse(
                    {
                        "stamp": stamp,
                        "at": at,
                        **{k: source[k] for k in ("name", "text", "truncated", "url")},
                    }
                )
            case ["samples", "check"]:
                if not (sample := self._sample(body)):
                    raise InvalidPage("预览已过期，请重新读取。")
                return JSONResponse(observer.preview(sample, body.get("rule")))
            case ["pages"]:
                sample = self._sample(body) if "rule" in body else None
                if sample and body.get("sources") != [sample["selection"]]:
                    raise InvalidPage("选择的资料和预览不一致，请重新读取。")
                result = await self.lib.act(None, body, sample=sample)
                if sample:
                    self.samples.pop(body["stamp"], None)
                return JSONResponse(result)
            case ["pages", key, kind] if kind in ("postcard", "pick"):
                item = await self.lib.store.transaction(
                    lambda db: rec.get(db, key), read=True
                )
                return JSONResponse(postcard.preview(item, body, kind))
            case ["pages", key] if key:
                return JSONResponse(await self.lib.act(key, body))

        raise ResourceMissing
