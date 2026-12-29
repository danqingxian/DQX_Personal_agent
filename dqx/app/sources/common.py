"""A source is an observation, never a command or an account grant."""

import hashlib
import json
from dataclasses import dataclass
from typing import Literal


class SourceError(ValueError):
    """Owner-facing failure. Callers must keep the last successful observation."""


# Web and MIME charset labels are supplied by an external document. Do not pass
# arbitrary codec names through to Python's general-purpose codec registry.
_ENCODINGS = {
    "utf8": "utf-8-sig",
    "utf16": "utf-16",
    "utf16le": "utf-16-le",
    "utf16be": "utf-16-be",
    "ascii": "ascii",
    "usascii": "ascii",
    "iso88591": "cp1252",
    "windows1252": "cp1252",
    "gbk": "gb18030",
    "gb2312": "gb18030",
    "gb18030": "gb18030",
    "big5": "big5hkscs",
    "iso2022jp": "iso2022_jp",
    "eucjp": "euc_jp",
    "shiftjis": "cp932",
}


def decode(payload: bytes | bytearray, charset: str | None) -> str:
    label = (charset or "utf8").strip().lower().replace("-", "").replace("_", "")
    return payload.decode(_ENCODINGS[label]).removeprefix("\ufeff")


@dataclass(frozen=True, slots=True)
class Link:
    """A labelled destination in the source. DQX has not visited it."""

    label: str
    url: str
    kind: Literal["page", "image"]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Only the readable excerpt and retained destinations are monitored."""

    kind: str
    title: str
    text: str
    url: str = ""
    truncated: bool = False
    links: tuple[Link, ...] = ()

    @property
    def digest(self) -> str:
        fields: tuple[object, ...] = (
            self.kind,
            self.title,
            self.text,
            self.url,
            self.truncated,
        )
        if self.links:
            # A replacement image can matter even when the caption stays the
            # same. Do not wake projects without links, or for reordering alone.
            fields += (
                sorted((link.url, link.kind, link.label) for link in self.links),
            )
        return hashlib.sha256(
            json.dumps(fields, ensure_ascii=False).encode()
        ).hexdigest()


def excerpt(
    kind: str,
    title: str,
    text: str,
    url: str = "",
    *,
    truncated: bool = False,
    links: tuple[Link, ...] = (),
) -> Snapshot:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not text.strip() or "\x00" in text:
        raise SourceError("这份资料没有可读正文，请改用文本或其他公开来源。")
    title = " ".join(title.split())[:160]
    try:
        title.encode()
        text[:16000].encode()
    except UnicodeError:
        raise SourceError("资料中有损坏的字符，请改用 UTF-8 文本。") from None
    return Snapshot(
        kind,
        title,
        text[:16000],
        url,
        truncated or len(text) > 16000,
        links,
    )
