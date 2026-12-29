"""Exercise the packaged relay process with DQX and Mac clients on loopback.

    uv run python -m evals.link          # relay down 10 s, retry (0.2, 1)
    uv run python -m evals.link --real   # relay down 600 s, retry (1, 60)

The relay restarts with the same port and device file in a temporary directory.
"""

import argparse
import asyncio
import hashlib
import secrets
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from dqx.link.device import Device
from dqx.link.host import Host
from dqx.link.keys import b64u, device_id, generate
from dqx.link.relay import Offline
from tests.fake_link import Paired

TEN_MIB = 10 * 1024 * 1024


@asynccontextmanager
async def relay(devices: Path, port: int = 0) -> AsyncIterator[str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-m",
        "dqx.link.server",
        "--devices",
        str(devices),
        "--port",
        str(port),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        async with asyncio.timeout(10):
            url = (await process.stdout.readline()).decode().strip()
        if not url.startswith("ws://"):
            raise RuntimeError("The relay did not start")
        yield url
    finally:
        if process.returncode is None:
            process.terminate()
        if await process.wait():
            raise RuntimeError("The relay exited unsuccessfully")


async def until(check: Callable[[], bool], seconds: float) -> float:
    """Seconds until `check` holds; TimeoutError after `seconds`."""
    started = time.monotonic()
    async with asyncio.timeout(seconds):
        while True:
            if check():
                return time.monotonic() - started
            await asyncio.sleep(0.05)


def digest(data: str) -> dict[str, Any]:
    return {"size": len(data), "sha256": hashlib.sha256(data.encode()).hexdigest()}


async def handle(peer: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "blob":
        return {"blob": secrets.token_hex(TEN_MIB // 2)}
    if method == "store":
        return digest(params["blob"])
    return {"peer": peer, "method": method}


async def main(devices: Path, down: float, retry: tuple[float, float]) -> None:
    async with AsyncExitStack() as servers:
        url = await servers.enter_async_context(relay(devices))
        await exercise(url, devices, servers, down, retry)


async def exercise(
    url: str,
    devices: Path,
    servers: AsyncExitStack,
    down: float,
    retry: tuple[float, float],
) -> None:
    paired = Paired()
    dqx, mac, mac_token = generate(), generate(), b64u(secrets.token_bytes(32))
    dqx_id, mac_id = device_id(dqx.public), device_id(mac.public)
    seen: list[str] = []

    def device(code: str | None, statuses: list[str]) -> Device:
        return Device(
            url, mac, mac_token, dqx_id, dqx.public, handle, statuses.append,
            name="MacBook", code=code, retry=retry,
        )  # fmt: skip

    host = Host(
        url, dqx, b64u(secrets.token_bytes(32)), paired, handle, lambda d, o: None,
        name="dqx", retry=retry,
    )  # fmt: skip
    code, _ = paired.code.open()
    mac_end = device(code, seen)

    def online() -> bool:
        return host.online(mac_id) and seen[-1:] == ["online"]

    tasks = [asyncio.create_task(host.run()), asyncio.create_task(mac_end.run())]
    try:
        took = await until(online, 30)
        assert paired.keys == {mac_id: mac.public} and not paired.code.is_open()
        print(f"ok pairing: both ends online in {took:.2f} s, code used up", flush=True)

        assert (await mac_end.call("computer.hello", {}, 10))["peer"] == mac_id
        assert (await host.call(mac_id, "work.get", {}, 10))["peer"] == dqx_id
        print("ok calls both ways: Mac -> DQX and DQX -> Mac", flush=True)

        blob = secrets.token_hex(TEN_MIB // 2)
        started = time.monotonic()
        assert await mac_end.call("store", {"blob": blob}, 60) == digest(blob)
        up = time.monotonic() - started
        started = time.monotonic()
        answer = await host.call(mac_id, "blob", {}, 60)
        assert len(answer["blob"]) == TEN_MIB
        print(
            f"ok 10 MiB: Mac -> DQX request {up:.2f} s, "
            f"DQX -> Mac call with a 10 MiB answer {time.monotonic() - started:.2f} s",
            flush=True,
        )

        await servers.aclose()
        await until(lambda: seen[-1] == "offline" and not host.online(mac_id), 30)
        await asyncio.sleep(down)
        port = urlsplit(url).port
        assert port is not None
        restarted = await servers.enter_async_context(relay(devices, port))
        assert restarted == url
        bound = retry[1] * 1.2 + 5
        took = await until(online, bound + 30)
        assert took <= bound, f"back after {took:.1f} s, allowed {bound:.1f} s"
        assert (await mac_end.call("after", {}, 10))["peer"] == mac_id
        print(
            f"ok reconnect: relay down {down:g} s, both ends back {took:.2f} s after it "
            f"returned (allowed {bound:.1f} s)",
            flush=True,
        )

        paired.revoke(mac_id)
        host.drop(mac_id)
        took = await until(lambda: tasks[1].done(), 5)
        assert seen[-1] == "revoked" and not host.online(mac_id)
        try:
            await host.call(mac_id, "work.get", {}, 5)
            raise AssertionError("A revoked Mac still answered")
        except Offline:
            pass
        again: list[str] = []
        fresh, _ = paired.code.open()
        await asyncio.wait_for(device(fresh, again).run(), 10)
        assert again == ["connecting", "revoked"] and paired.code.is_open()
        print(
            f"ok revoke: Mac revoked {took:.2f} s after the drop; "
            "a fresh code does not bring it back",
            flush=True,
        )
        print("link eval passed against dqx.link.server")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--real", action="store_true", help="relay down 600 s, default backoff"
    )
    options = parser.parse_args()
    with TemporaryDirectory() as folder:
        asyncio.run(
            main(
                Path(folder) / "devices.json",
                600 if options.real else 10,
                (1, 60) if options.real else (0.2, 1),
            )
        )
