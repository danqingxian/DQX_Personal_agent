"""A read-only interface shared by first import and subsequent refreshes."""

import asyncio
from urllib.parse import urlsplit

import httpx

from .calendar import calendar
from .common import Link, Snapshot, SourceError, excerpt
from .formats import feed, page
from .github import REPO, github
from .mail import mail
from .network import Response, checked_url, read
from .weather import weather

__all__ = ["Link", "Snapshot", "SourceError", "canonical_url", "document", "fetch"]


def document(name: str, content: str | bytes) -> Snapshot:
    """Parse provided text or a raw email. The name is a title, not a path."""
    if not isinstance(content, (str, bytes)) or not isinstance(name, str):
        raise SourceError("请提供文字资料或 UTF-8 文本文件。")
    name = " ".join(name.split()) or "粘贴的文字"
    try:
        name.encode()
        raw = content.encode() if isinstance(content, str) else content
        if len(raw) > 1024 * 1024:
            raise SourceError("单份文件不能超过 1 MiB，请缩小范围。")
        if name.lower().endswith(".eml"):
            return mail(name, raw)
        content = raw.decode("utf-8-sig")
    except UnicodeError:
        raise SourceError("请确认这是 UTF-8 文本。") from None
    if name.lower().endswith(".ics") or content.lstrip().upper().startswith(
        "BEGIN:VCALENDAR"
    ):
        return calendar(name, content)
    return excerpt("document", name, content)


def _parse(response: Response) -> Snapshot:
    path = urlsplit(response.url).path
    if (
        path.lower().endswith(".ics")
        or response.media
        in {"text/calendar", "application/ics", "application/calendar"}
        or response.text.lstrip().upper().startswith("BEGIN:VCALENDAR")
    ):
        return calendar(path.split("/")[-1] or "公开日历", response.text, response.url)
    if (
        response.media.endswith("xml")
        and response.media != "application/xhtml+xml"
        or path.lower().endswith((".rss", ".atom", ".xml"))
    ):
        return feed(response)
    return weather(response) or page(response)


def canonical_url(address: str) -> str:
    """Validate the public link before storage. DNS is checked again at each read."""
    if not isinstance(address, str):
        raise SourceError("请填写公开链接。")
    address = address.strip()
    if REPO.fullmatch(address):
        address = "https://github.com/" + address
    elif address.startswith("github.com/"):
        address = "https://" + address
    return str(checked_url(address))


async def fetch(url: str) -> Snapshot:
    """Read a public HTTPS URL or GitHub owner/repo. No sign-in, scripts or writes."""
    try:
        target = httpx.URL(canonical_url(url))
        async with (
            asyncio.timeout(20),
            httpx.AsyncClient(trust_env=False, timeout=8) as client,
        ):
            result = await github(client, target)
            if result is not None:
                return result
            return await asyncio.to_thread(_parse, await read(client, str(target)))
    except SourceError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise SourceError("读取来源超时，请稍后重试。") from None
    except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise SourceError(
            "无法读取这个公开链接，请检查网络和网址，或直接粘贴正文。"
        ) from None
