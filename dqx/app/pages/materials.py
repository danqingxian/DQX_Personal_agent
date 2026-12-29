"""Attachments are capabilities selected by the owner, not paths picked by a model."""

import asyncio
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from dqx.app import sources
from dqx.app.sources import office
from dqx.runtime.store import SQLiteStore

from . import files, spaces
from .compose import Data, InvalidPage, string


def _snapshot(source: Data, read: sources.Snapshot) -> Data:
    return {
        **source,
        "name": source["name"] if source["type"] == "file" else read.title,
        "kind": read.kind,
        "url": read.url,
        "text": read.text,
        "digest": read.digest,
        "truncated": read.truncated,
        "links": [asdict(link) for link in read.links],
    }


def additions(raw: object) -> list[Data]:
    if (
        not isinstance(raw, list)
        or len(raw) > 8
        or any(not isinstance(s, dict) for s in raw)
    ):
        raise InvalidPage("一件事最多可以选 8 份资料。")
    prepared = []
    for entry in raw:
        if "path" in entry:
            raise InvalidPage("请上传文件，不接受本机路径。")
        kind = entry.get("type")
        source: Data = {
            "type": kind,
            "id": "m" + uuid4().hex[:14],
            "kind": "",
            "url": "",
            "text": "",
            "truncated": False,
            "digest": "",
        }
        if kind == "url":
            address = sources.canonical_url(entry.get("url", ""))
            source.update(name=address, url=address, address=address)
        elif kind == "file":
            if set(entry) != {"type", "ref"}:
                raise InvalidPage("请用上传后的文件编号选择资料，不接受文件路径。")
            source["ref"] = string(entry["ref"], 32)
        elif kind == "space":
            source.update(
                instance=string(entry.get("instance"), 32),
                name=string(entry.get("name"), 255),
            )
            if "row" in entry:
                source["row"] = string(entry["row"], 180)
        elif kind == "text":
            snapshot = sources.document(
                string(entry.get("name", "粘贴内容"), 255), entry.get("text", "")
            )
            source = _snapshot(source, snapshot)
        else:
            raise InvalidPage("请选择文件、公开链接或直接贴入文字。")
        prepared.append(source)
    return prepared


def public(source: Data) -> Data:
    if source["type"] == "file":
        return {k: source[k] for k in ("id", "type", "name", "ref")}
    return {k: v for k, v in source.items() if k != "address"}


class Materials:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self._office = office.Reader()

    def _parse(self, name: str, content: bytes) -> sources.Snapshot:
        if Path(name).suffix.lower() in office.EXTENSIONS:
            return self._office.read(name, content)
        return sources.document(name, content)

    async def observe(self, source: Data) -> Data:
        match source["type"]:
            case "space":
                snapshot = await self.store.transaction(
                    lambda db: spaces.snapshot(
                        db, source["instance"], source.get("row", "")
                    ),
                    read=True,
                )
                return _snapshot(source, snapshot)
            case "file":
                content = await self.store.transaction(
                    lambda db: files.read(db, source["ref"]), read=True
                )
                return _snapshot(
                    source,
                    await asyncio.to_thread(self._parse, source["name"], content),
                )
            case "url":
                return _snapshot(source, await sources.fetch(source["address"]))
            case "text":
                return source
            case _:
                raise sources.SourceError("无法识别这个来源。")

    async def preview(self, attachment: object) -> Data:
        (source,) = additions([attachment])
        if source["type"] == "text":
            raise InvalidPage("请选择会变化的文件、记录或公开链接。")
        if source["type"] == "file":
            await self.store.transaction(lambda db: files.attach(db, source), read=True)
        return await self.observe(source)
