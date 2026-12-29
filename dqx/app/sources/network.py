"""Bounded, credential-free reads of public HTTPS documents."""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass

import httpx

from .common import SourceError, decode

MAX_BYTES = 4 * 1024 * 1024
_AUTH_FIELD = re.compile(
    r"(?:^|[_-])(?:(?:(?:access|refresh|auth|feed|calendar|subscription)[_-]?)?token"
    r"|api[_-]?key|auth(?:orization)?|credential|password|secret|session(?:id)?|sig(?:nature)?|key|code)$",
    re.IGNORECASE,
)


def _private_subscription(url: httpx.URL) -> bool:
    host, path = url.host.rstrip("."), url.path.lower()
    if url.userinfo or any(_AUTH_FIELD.search(k) for k in url.params):
        return True
    if "/private-" in path or "/private/" in path or "/secret/" in path:
        return True
    if host in {"calendar.google.com", "www.google.com"} and "/calendar/ical/" in path:
        return "/public/" not in path
    if host.endswith(
        (".icloud.com", ".office365.com", ".outlook.com", ".office.com", ".live.com")
    ):
        return path.endswith(".ics") or "/published/" in path
    if path.endswith(".ics"):
        return bool(re.search(r"/[a-z0-9_-]{32,}(?:/|\.ics)", path))
    return False


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_global and not ip.is_multicast


def checked_url(address: str) -> httpx.URL:
    if (
        not address
        or len(address) > 4096
        or "\\" in address
        or not address.isprintable()
    ):
        raise SourceError("链接格式有误，请粘贴完整的公开 HTTPS 地址。")
    try:
        url = httpx.URL(address)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise SourceError("无法识别这个链接，请检查网址。") from None
    if url.scheme != "https" or not url.host or url.port is not None:
        raise SourceError(
            "请用默认端口的公开 HTTPS 网址，或填写 GitHub 的 owner/repo。"
        )
    try:
        public = _public(ipaddress.ip_address(url.host))
    except ValueError:
        host = url.host.rstrip(".")
        public = "." in host and not host.endswith(
            (".local", ".internal", ".localhost")
        )
    if not public:
        raise SourceError("这里只能连接公开网站。请改用公开链接，或直接导入文件。")
    if _private_subscription(url):
        raise SourceError("请勿粘贴带登录信息或密钥的链接。可先导出文件再导入。")
    return url.copy_with(fragment=None)


@dataclass(frozen=True, slots=True)
class Response:
    url: str
    media: str
    text: str


async def _request(client: httpx.AsyncClient, url: httpx.URL) -> httpx.Response:
    # Use the same public address we checked, with the original TLS hostname.
    addresses = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host, 443, type=socket.SOCK_STREAM
    )
    ips = [ipaddress.ip_address(info[4][0]) for info in addresses]
    if not ips or not all(map(_public, ips)):
        raise SourceError("这里只能连接公开网站。请改用公开链接，或直接导入文件。")

    async def request_at(
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> httpx.Response:
        request = httpx.Request(
            "GET",
            url.copy_with(host=str(ip)),
            headers={
                "Host": url.netloc.decode("ascii"),
                "User-Agent": "DQX/0.1",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
            extensions={"sni_hostname": url.raw_host.decode("ascii")},
        )
        return await client.send(
            request, stream=True, auth=None, follow_redirects=False
        )

    try:
        return await request_at(ips[0])
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return await request_at(ips[-1])


def _decode(data: bytearray, charset: str | None, media: str) -> str:
    if not charset and (media == "text/html" or media.endswith("xml")):
        match = re.search(
            rb"""(?:<meta\s+charset|<\?xml[^>]*?encoding)\s*=\s*['"]?([-.\w]+)""",
            data[:4096],
            re.IGNORECASE,
        )
        charset = match[1].decode("ascii") if match else None
    try:
        text = decode(data, charset)
    except (UnicodeError, LookupError):
        raise SourceError("无法读取网站使用的字符编码。可改用 UTF-8 文本。") from None
    if not text.strip() or "\x00" in text:
        raise SourceError("网站没有返回可读正文，请检查链接或改用文件。")
    return text


async def read(client: httpx.AsyncClient, address: str) -> Response:
    url = checked_url(address)
    for _ in range(4):
        response = await _request(client, url)
        try:
            if response.has_redirect_location:
                target = checked_url(str(url.join(response.headers["location"])))
                if target.host.removeprefix("www.") != url.host.removeprefix("www."):
                    raise SourceError(
                        "来源跳到了其他网站，请核对后直接添加最终公开链接。"
                    )
                url = target
                continue
            status = response.status_code
            if status == 429 or (
                status == 403 and response.headers.get("x-ratelimit-remaining") == "0"
            ):
                raise SourceError("网站暂时限制了读取次数，请稍后重试。")
            if status != 200:
                raise SourceError(
                    f"网站返回 HTTP {status}，请确认链接公开可读，或稍后重试。"
                )
            media = (
                response.headers.get("content-type", "")
                .partition(";")[0]
                .lower()
                .strip()
            )
            if not (
                media.startswith("text/")
                or media.endswith(("+xml", "+json"))
                or media
                in {
                    "application/json",
                    "application/xml",
                    "application/ics",
                    "application/calendar",
                }
            ):
                raise SourceError("这个链接不是可读网页、文本、日历或订阅源。")
            if (
                response.headers.get("content-encoding", "identity").lower()
                != "identity"
            ):
                raise SourceError("网站只提供了压缩内容，请导出文本后再导入。")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise SourceError("远程资料超过 4 MiB，请缩小范围或另选一页。")
                data.extend(chunk)
            text = await asyncio.to_thread(
                _decode, data, response.charset_encoding, media
            )
            return Response(str(url), media, text)
        finally:
            await response.aclose()
    raise SourceError("网页重定向次数过多，请改用最终公开链接。")
