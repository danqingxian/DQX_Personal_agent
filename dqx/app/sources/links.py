"""Keep a few document-authored destinations. Discovery never resolves or visits them."""

import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .common import Link
from .network import checked_url

type Attributes = dict[str, str | None]

_RASTER = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")
_NOISE = re.compile(
    r"(?:^|[-_ /])(?:pagination|pager|next|prev|previous|breadcrumbs?|social|share|random|"
    r"notification-bar|banner|ads?|advertisement|promo|sponsored|newsletter|"
    r"login|logout|signin|signout|unsubscribe|redirect|tracking|tracker|pixel|spacer|"
    r"placeholder|avatar|favicon|logo|sprite|icon[s]?)(?:$|[-_ /.])",
    re.IGNORECASE,
)
_PARAMETER = re.compile(
    "id|p|page_id|lang|locale|v|article|post|ver|w|h|width|height|fit|crop|auto|"
    "fm|format|q|quality|dpr|size|resize|scale"
)
_PAGINATION = re.compile(
    r"(?:more|read more|next|prev(?:ious)?)(?: page)?|更多|上一[页张]|下一[页张]|返回顶部",
    re.IGNORECASE,
)


def _destination(base: str, raw: str) -> str:
    raw = raw.strip()
    if (
        not raw
        or raw.startswith(("#", "///"))
        or len(raw) > 1536
        or not raw.isprintable()
    ):
        return ""
    try:
        url = checked_url(urljoin(base, raw))
        # A link is not a read. We cannot check DNS without contacting an
        # additional party. Only keep ordinary domain names and simple public
        # document IDs or image transformations, never opaque query strings.
        host = url.raw_host.decode("ascii").rstrip(".")
        if not re.fullmatch(r"[a-z0-9.-]+\.(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})", host):
            return ""
        path = url.path.lower()
        if (
            host.endswith((".home", ".lan", ".corp", ".home.arpa"))
            or host.startswith(("pixel.", "tracking.", "analytics.", "ads."))
            or _NOISE.search(path)
            or re.search(r"/page/\d+/?$", path)
            or path.rstrip("/").endswith(("/archive", "/search", "/feed", "/rss"))
            or path.endswith((".exe", ".pkg", ".dmg", ".zip", ".js", ".svg", ".sh"))
        ):
            return ""
        for key, value in url.params.multi_items():
            name = key.lower()
            if name.startswith("utm_") or name in {"gclid", "fbclid"}:
                url = url.copy_remove_param(key)
                continue
            if (
                not _PARAMETER.fullmatch(name)
                or not re.fullmatch(r"[\w.,-]{1,32}", value)
                or (name in {"q", "quality"} and not value.isdecimal())
                or (
                    name in {"w", "h", "width", "height"}
                    and value.isdecimal()
                    and int(value) < 64
                )
            ):
                return ""
        target = str(url)
        return target if len(target) <= 1536 else ""
    except (ValueError, httpx.InvalidURL):
        return ""


def _raster(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(_RASTER)


def _image(base: str, attrs: Attributes, full: str = "") -> str:
    if (
        "hidden" in attrs
        or attrs.get("aria-hidden") == "true"
        or attrs.get("role") == "presentation"
        or _NOISE.search(attrs.get("class") or "")
    ):
        return ""
    if re.search(
        r"display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:[;\s]|$)|"
        r"(?:width|height)\s*:\s*[0-9]px",
        attrs.get("style") or "",
        re.IGNORECASE,
    ):
        return ""
    for key in ("width", "height"):
        size = re.fullmatch(r"(\d{1,5})(?:px)?", (attrs.get(key) or "").strip())
        if size and int(size[1]) < 64:
            return ""
    if _raster(full):
        return full
    # Prefer the largest declared raster. Never manufacture a full-size path
    # by deleting query parameters or rewriting a CDN's URL.
    candidates = [(0.0, attrs.get("src") or "")]
    srcset = attrs.get("srcset") or ""
    if len(srcset) <= 16384 and "data:" not in srcset.lower():
        for entry in srcset.split(",")[:32]:
            match = re.fullmatch(r"\s*(\S+)\s+(\d{1,5}(?:\.\d{1,3})?)(w|x)\s*", entry)
            if match and (match[3] != "w" or float(match[2]) >= 64):
                candidates.append((float(match[2]), match[1]))
    for _, raw in sorted(candidates, reverse=True):
        url = _destination(base, raw)
        if _raster(url):
            return url
    return ""


def _label(text: str) -> str:
    text = " ".join(text.split())
    return text[:100] if text.isprintable() else ""


@dataclass(slots=True)
class _Picture:
    url: str
    detail: str
    label: str


@dataclass(slots=True)
class _Anchor:
    url: str
    start: int
    hint: str
    picture: _Picture | None = None


class PageLinks:
    """Observe the same visible text stream as the excerpt, with priority to main."""

    def __init__(self, address: str, text: list[str]) -> None:
        self.address = address
        self.base: str | None = None
        self.text = text
        self.main = False
        self.metadata: dict[str, str] = {}
        self._reset()

    def _reset(self) -> None:
        self.ignored: list[str] = []
        self.anchor: _Anchor | None = None
        self.paragraph: tuple[str, int] | None = None
        self.caption: tuple[str, int, _Picture] | None = None
        self.pending: tuple[int, _Picture] | None = None
        self.pictures: list[_Picture] = []
        self.pages: dict[str, Link] = {}
        self.inline: dict[str, Link] = {}
        self.seen = 0

    def start(self, tag: str, attrs: Attributes, focused: bool) -> None:
        if focused and not self.main:
            self.main = True
            self._reset()
        if self.main and not focused:
            return
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.append(tag)
            return
        if tag == "base" and self.base is None and attrs.get("href"):
            # An invalid base makes relative links unusable. Do not invent
            # alternative destinations relative to the document itself.
            self.base = _destination(self.address, attrs.get("href") or "")
            return
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key in {
                "og:image",
                "og:image:alt",
                "og:image:width",
                "og:image:height",
                "twitter:image",
                "twitter:image:alt",
            }:
                self.metadata.setdefault(key, attrs.get("content") or "")
            return
        if tag in {"aside", "header", "form", "button"} or (
            tag in {"a", "div", "section", "ul", "ol", "li"}
            and (
                attrs.get("role") in {"navigation", "banner", "contentinfo"}
                or any(
                    _NOISE.search(attrs.get(k) or "") for k in ("class", "id", "rel")
                )
            )
        ):
            self.ignored.append(tag)
            return
        if tag in {"p", "td", "th", "li"}:
            self.paragraph = tag, len(self.text)
        if tag in {"h1", "h2", "h3", "figcaption"} and self.pending:
            start, picture = self.pending
            if len(self.text) - start < 20 and not "".join(self.text[start:]).strip():
                self.caption = tag, len(self.text), picture
            self.pending = None
        if tag not in {"a", "img"} or self.seen >= 256:
            return
        self.seen += 1
        base = self.address if self.base is None else self.base
        if tag == "a":
            href = _destination(base, attrs.get("href") or "")
            hint = attrs.get("aria-label") or attrs.get("title") or ""
            self.anchor = _Anchor(href, len(self.text), hint)
        elif len(self.pictures) < 8:
            target = self.anchor.url if self.anchor else ""
            url = _image(base, attrs, target)
            if not url:
                return
            label = attrs.get("title") or attrs.get("alt") or ""
            picture = _Picture(url, target if target != url else "", _label(label))
            self.pictures.append(picture)
            self.pending = len(self.text), picture
            if self.anchor:
                self.anchor.picture = picture

    def end(self, tag: str) -> None:
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if self.paragraph and tag == self.paragraph[0]:
            self.paragraph = None
        if self.caption and tag == self.caption[0]:
            _, start, picture = self.caption
            label = _label("".join(self.text[start:]))
            slug = re.sub(r"[\W_]+", "-", label.casefold()).strip("-")
            # The next heading may introduce another story. Match it to the
            # image's own permalink before using it as a title.
            if label and (
                tag == "figcaption"
                or (
                    len(slug) >= 4
                    and slug in unquote(urlsplit(picture.detail).path).casefold()
                )
            ):
                picture.label = label
            self.caption = None
        if tag == "a" and self.anchor:
            anchor, self.anchor = self.anchor, None
            label = _label("".join(self.text[anchor.start :])) or _label(anchor.hint)
            if anchor.picture:
                anchor.picture.label = anchor.picture.label or label
                return
            url = anchor.url
            if (
                not url
                or len(label) < 2
                or label.isdigit()
                or _PAGINATION.fullmatch(label)
            ):
                return
            if _raster(url) and len(self.pictures) < 8:
                self.pictures.append(_Picture(url, "", label))
                return
            group = self.pages
            if self.paragraph:
                block, since = self.paragraph
                if block in {"td", "th"} or any(
                    s.strip() for s in self.text[since : anchor.start]
                ):
                    group = self.inline
            if len(group) < 16:
                group.setdefault(url, Link(label, url, "page"))

    def result(self) -> tuple[Link, ...]:
        links: dict[str, Link] = {}
        for photo in self.pictures:
            if photo.label:
                links.setdefault(photo.url, Link(photo.label, photo.url, "image"))
                if photo.detail:
                    links.setdefault(
                        photo.detail, Link(photo.label, photo.detail, "page")
                    )
        # Social previews may predate a rotating main image. Require an
        # explicit description and use them only if the body supplied none.
        if not self.pictures:
            for key in ("og:image", "twitter:image"):
                alt = _label(self.metadata.get(key + ":alt", ""))
                url = _image(
                    self.address,
                    {
                        "src": self.metadata.get(key, ""),
                        "width": self.metadata.get(key + ":width"),
                        "height": self.metadata.get(key + ":height"),
                    },
                )
                if alt and url:
                    links[url] = Link(alt, url, "image")
                    break
        for url, link in self.pages.items():
            links.setdefault(url, link)
        # A linked illustration already names its associated article.
        # Other links embedded in that story can describe different pictures.
        if not any(p.detail and p.label for p in self.pictures):
            for url, link in self.inline.items():
                links.setdefault(url, link)
        links.pop(self.address, None)
        return tuple(links.values())[:8]
