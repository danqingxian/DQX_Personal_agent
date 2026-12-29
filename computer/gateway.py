"""Private HTTP previews. Never put app code or app cookies on DQX's origin."""

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from computer.projects import DISK
from computer.protocol import SLUG
from computer.workloads import APP, states

# Ask the app's own network namespace. No host URL, port or credentials can
# reach the app, and Docker publishes no port in either direction.
REQUEST = """
import http.client,json,sys
method,path,mime=json.loads(sys.stdin.buffer.readline())
client=http.client.HTTPConnection('localhost',8000,timeout=9)
client.request(method,path,sys.stdin.buffer.read(),{"Content-Type":mime,"Connection":"close"})
reply=client.getresponse()
print(json.dumps([reply.status,reply.getheader("Content-Type","application/octet-stream")]),flush=True)
sys.stdout.buffer.write(reply.read(2097153))
"""
POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; object-src 'none'; frame-ancestors 'none'; "
    "frame-src 'none'; worker-src 'none'; base-uri 'none'; form-action 'self'"
)


async def forward(key: str, data: bytes) -> tuple[int, str, bytes]:
    if (await states()).get(APP + key) != "running":
        return 503, "text/plain", b"Service is not running."
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/docker",
        "exec",
        "-i",
        "--user=1000:1000",
        APP + key,
        "/usr/bin/python3",
        "-I",
        "-c",
        REQUEST,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdin and proc.stdout
    try:
        proc.stdin.write(data)
        proc.stdin.close()
        meta = json.loads(await proc.stdout.readline())
        if not isinstance(meta, list) or len(meta) != 2:
            raise ValueError
        code, mime = meta
        if (
            type(code) is not int
            or not 200 <= code <= 599
            or not isinstance(mime, str)
            or not re.fullmatch(r"[a-zA-Z0-9.+/-]+(?:; *charset=[a-zA-Z0-9_-]+)?", mime)
        ):
            raise ValueError
        try:
            await proc.stdout.readexactly(2097153)
            raise ValueError
        except asyncio.IncompleteReadError as eof:
            body = eof.partial
        if await proc.wait():
            raise ValueError
        return code, mime, body
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


async def request(reader: asyncio.StreamReader) -> tuple[int, str, bytes]:
    lines = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
    method, path, version = lines[0].split(" ")
    headers = {}
    for line in lines[1:-2]:
        key, value = line.split(":", 1)
        name = key.lower()
        if name in headers or not re.fullmatch("[a-z0-9-]+", name):
            raise ValueError
        headers[name] = value.strip()
    host = headers.get("host", "")
    slug = re.fullmatch(rf"({SLUG})\.localhost:18443", host)
    if (
        not slug
        or version not in ("HTTP/1.1", "HTTP/1.0")
        or method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
        or not path.startswith("/")
        or path.startswith("//")
        or "transfer-encoding" in headers
        or headers.get("sec-fetch-site", "none") not in ("none", "same-origin")
        or headers.get("origin", "http://" + host) != "http://" + host
        or (method not in ("GET", "HEAD") and "origin" not in headers)
    ):
        return 403, "text/plain", b"Private application"
    size = int(headers.get("content-length", "0"))
    if not 0 <= size <= 1048576:
        raise ValueError
    payload = json.dumps(
        [method, path, headers.get("content-type", "application/octet-stream")]
    ).encode()
    return await forward(slug[1], payload + b"\n" + await reader.readexactly(size))


async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        try:
            async with asyncio.timeout(15):
                code, mime, body = await request(r)
        except (
            OSError,
            ValueError,
            asyncio.LimitOverrunError,
            asyncio.IncompleteReadError,
        ):
            code, mime, body = (
                503,
                "text/plain",
                b"Application unavailable. Check its status in DQX.",
            )
        headers = (
            f"HTTP/1.1 {code} Response\r\nContent-Type: {mime}\r\nContent-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\nX-Content-Type-Options: nosniff\r\n"
            "Cross-Origin-Resource-Policy: same-origin\r\nReferrer-Policy: no-referrer\r\n"
            f"Content-Security-Policy: {POLICY}\r\n\r\n"
        )
        w.write(headers.encode() + body)
        await w.drain()
    finally:
        w.close()


@asynccontextmanager
async def listen(control: Path) -> AsyncIterator[None]:
    if not await asyncio.to_thread(DISK.is_mount):
        yield
        return
    path = control.with_name("apps.sock")
    await asyncio.to_thread(path.unlink, missing_ok=True)
    slots = asyncio.Semaphore(6)

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async with slots:
            await handle(r, w)

    async with await asyncio.start_unix_server(serve, path, limit=16384):
        import grp

        os.chown(path, 0, grp.getgrnam("dqx-ipc").gr_gid)
        await asyncio.to_thread(path.chmod, 0o660)
        yield
