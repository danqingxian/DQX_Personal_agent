"""The browser and the package installer share a public-only outbound connection."""

import asyncio
import re
import socket
from ipaddress import ip_address


async def relay(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
    while block := await source.read(65536):
        target.write(block)
        await target.drain()
    target.write_eof()


async def connect_public(
    host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if port not in {80, 443}:
        raise PermissionError
    # Pin the actual connection to a verified public address.
    for family, _, _, _, address in await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        ip = ip_address(address[0])
        if ip.is_global and not ip.is_multicast:
            return await asyncio.open_connection(str(ip), port, family=family)
    raise PermissionError


async def registry(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    upstream = None
    try:
        async with asyncio.timeout(35):
            header = await r.readuntil(b"\r\n\r\n")
            target = re.fullmatch(
                rb"CONNECT (registry\.npmjs\.org|pypi\.org|files\.pythonhosted\.org):443 HTTP/1\.[01]",
                header.split(b"\r\n", 1)[0],
            )
            if not target:
                w.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                await w.drain()
                return
            reader, upstream = await connect_public(target[1].decode(), 443)
            w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await w.drain()
            await asyncio.gather(relay(r, upstream), relay(reader, w))
    except (
        OSError,
        RuntimeError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        # The installer reports proxy failures to the caller.
        w.close()
    finally:
        w.close()
        if upstream:
            upstream.close()
