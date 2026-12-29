"""Extract text users can cite. No scripts, embedded resources or feed links are fetched."""

import json
import re
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

from .common import Link, Snapshot, SourceError, excerpt
from .links import PageLinks
from .network import Response, checked_url


class PageText(HTMLParser):
    blocks = frozenset(
        [
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "p",
            "div",
            "section",
            "article",
            "li",
            "br",
            "tr",
            "pre",
            "title",
            "blockquote",
            "dt",
            "dd",
            "hr",
        ]
    )
    skip = frozenset(
        ["script", "style", "noscript", "template", "svg", "nav", "footer"]
    )

    def __init__(self, *, readme: bool = False, address: str = "") -> None:
        super().__init__()
        self.readme = readme
        self.focus: list[str] = []
        self.selected: list[str] = []
        self.hidden: list[str] = []
        self.parts: list[str] = []
        self.links = PageLinks(address, self.parts) if address else None
        self.title: list[str] = []
        self.in_title = False

    def _ignored(self, tag: str, attrs: dict[str, str | None]) -> bool:
        if tag in self.skip:
            return True
        if tag in {"br", "hr"} or (
            tag not in self.blocks
            and tag
            not in {
                "main",
                "span",
                "aside",
                "a",
                "ul",
                "ol",
                "figure",
                "figcaption",
                "picture",
            }
        ):
            return False
        style = attrs.get("style") or ""
        return (
            "hidden" in attrs
            or attrs.get("aria-hidden") == "true"
            or bool(
                re.search(
                    r"display\s*:\s*none|visibility\s*:\s*hidden", style, re.IGNORECASE
                )
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.append(tag)
            return
        props = dict(attrs)
        if self._ignored(tag, props):
            self.hidden.append(tag)
            return
        if tag == "title":
            self.in_title = True
        focused = (
            tag == "article"
            if self.readme
            else tag == "main" or props.get("role") == "main"
        )
        if focused or (self.focus and tag == self.focus[-1]):
            self.focus.append(tag)
        if self.links:
            self.links.start(tag, props, bool(self.focus))
        if tag in self.blocks:
            self._append("\n")
        elif tag in {"td", "th"}:
            self._append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "title":
            self.in_title = False
        if self.links:
            self.links.end(tag)
        if tag in self.blocks:
            self._append("\n")
        if self.focus and tag == self.focus[-1]:
            self.focus.pop()

    def _append(self, text: str) -> None:
        self.parts.append(text)
        if self.focus:
            self.selected.append(text)

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        if self.in_title:
            self.title.append(data)
        else:
            self._append(data)

    def parse(self, html: str) -> str:
        try:
            self.feed(html)
            self.close()
        except AssertionError:
            # HTMLParser raises AssertionError for unsupported marked sections.
            raise SourceError("网页标记无法解析，请改用可读正文。") from None
        parts = self.selected if self.readme or self.selected else self.parts
        lines = (" ".join(line.split()) for line in "".join(parts).splitlines())
        return "\n".join(line for line in lines if line)


def _text(node: ET.Element, name: str) -> str:
    child = node.find("{*}" + name)
    return "" if child is None else " ".join(" ".join(child.itertext()).split())


def _entry_link(node: ET.Element, base: str) -> str:
    for link in node.findall("{*}link"):
        if link.get("rel", "alternate") != "alternate":
            continue
        raw = (link.get("href") or link.text or "").strip()
        if raw:
            try:
                return str(checked_url(urljoin(base, raw)))
            except ValueError:
                # A feed can also contain mailto, invalid or private links. Keep the title.
                continue
    return ""


class Entry(NamedTuple):
    heading: str
    link: str
    summary: str


def entries(response: Response) -> tuple[str, list[Entry]]:
    text = response.text
    if "\x00" in text or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise SourceError("订阅源包含不支持的 XML 声明，请选择其他公开来源。")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise SourceError("订阅源格式不完整，请检查 RSS 或 Atom 链接。") from None
    channel = root.find("{*}channel")
    if channel is None:
        channel = root
    nodes = channel.findall("{*}entry") or channel.findall("{*}item")
    items = []
    for node in nodes[:25]:
        link = _entry_link(node, response.url)
        when = (
            _text(node, "updated") or _text(node, "published") or _text(node, "pubDate")
        )
        name = _text(node, "title")
        body = (
            _text(node, "description")
            or _text(node, "summary")
            or _text(node, "content")
        )
        summary = PageText().parse(body) if "<" in body else body
        if not name and not summary:
            raise SourceError("有一条订阅内容缺少标题和正文，暂时无法完整读取。")
        heading = " · ".join(filter(None, (when, name)))
        items.append(Entry(heading, link, summary))
    if not items:
        raise SourceError("没有读到订阅条目，请确认这是带内容的 RSS 或 Atom 链接。")
    return _text(channel, "title") or urlsplit(response.url).netloc, items


def feed(response: Response) -> Snapshot:
    title, items = entries(response)
    lines = [
        "\n".join(filter(None, (heading, link, summary[:1800])))
        for heading, link, summary in items[:24]
    ]
    return excerpt(
        "feed",
        title,
        "\n\n".join(lines),
        response.url,
        truncated=len(items) > 24 or any(len(item.summary) > 1800 for item in items),
    )


def page(response: Response) -> Snapshot:
    address, media, text = response.url, response.media, response.text
    title = urlsplit(address).netloc
    links: tuple[Link, ...] = ()
    if media in ("text/html", "application/xhtml+xml"):
        parser = PageText(address=address)
        text = parser.parse(text)
        if not text:
            raise SourceError(
                "没有读到网页正文。若需要登录或运行脚本，请粘贴所需文字。"
            )
        title = "".join(parser.title).strip() or title
        if parser.links:
            links = parser.links.result()
    elif media == "application/json" or media.endswith("+json"):
        try:
            text = json.dumps(
                json.loads(text), ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            text.encode()
        except (ValueError, RecursionError):
            raise SourceError("收到的 JSON 无法读取，请检查来源。") from None
    return excerpt("page", title, text, address, links=links)
