"""Host broker for bot browsers, offline reading windows and named projects."""

import asyncio
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

# The systemd entry point runs this script in isolated Python mode.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from computer import containers, gateway, projects
from computer.network import connect_public, relay
from computer.protocol import REPLY_LIMIT, REQUEST_LIMIT, SOCKET, Data

IMAGE = "dqx-next-browser:current"
# Seconds a desk has to close Chromium after its client leaves. desk.cjs gives
# a slow browser.close() 3 s before it stops itself.
GRACE = 6


async def desk(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    """Relay one owner desk window to a throwaway container with no network."""
    # No profile, bridge or proxy socket: the desk only renders local material.
    name = "dqx-next-desk-" + secrets.token_hex(8)
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/docker",
        "run",
        "-i",
        "--rm",
        *containers.sandbox(),
        "--name",
        name,
        "--label",
        "dqx-next-desk=true",
        "-e",
        "HOME=/tmp",
        "-e",
        "DQX_DESK_CONTAINER=1",
        IMAGE,
        "node",
        "desk/desk.cjs",
        "/app/node_modules/playwright-core",
        "/usr/bin/chromium",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdin and process.stdout
    stdin, stdout = process.stdin, process.stdout

    async def upload() -> None:
        try:
            await relay(r, stdin)
        except OSError:
            # A reset client and an exited container both end the desk here.
            pass
        finally:
            # EOF makes desk.cjs close Chromium and exit.
            stdin.close()
        try:
            async with asyncio.timeout(GRACE):
                code = await process.wait()
        except TimeoutError:
            # Killing the docker client would leave the container running.
            await containers.cleanup("rm", "-f", name)
            try:
                async with asyncio.timeout(GRACE):
                    code = await process.wait()
            except TimeoutError:
                # The container is gone. A stuck docker client must not keep
                # this desk's slot.
                process.kill()
                code = await process.wait()
        # A stale image, an OOM kill or a failed Chromium start shows up here.
        # The container's own stderr stays discarded: it may hold page text.
        print("Desk exited", code, file=sys.stderr, flush=True)

    async def download() -> None:
        try:
            await relay(stdout, w)
        except OSError:
            # The client left mid-frame. Keep reading so docker run can exit.
            while await stdout.read(65536):
                pass

    leaving = asyncio.create_task(upload())
    try:
        await download()
    finally:
        # The container has gone. Closing the client also ends upload().
        w.close()
        await leaving


@dataclass
class BotBrowser:
    bot: str
    fixture_port: int | None = None
    approved: set[str] = field(default_factory=set)
    proxy: asyncio.Server | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    deadline: float = 0
    failures: int = 0

    @property
    def directory(self) -> Path:
        return containers.ROOT / self.bot

    @property
    def name(self) -> str:
        return "dqx-next-computer-" + self.bot

    async def connect(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.fixture_port:
            if host not in ("checkpoint", "fixtures.test") or port != 80:
                raise PermissionError
            return await asyncio.open_connection("localhost", self.fixture_port)
        return await connect_public(host, port)

    async def tunnel(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        upstream = None
        try:
            async with asyncio.timeout(15):
                version, n = await r.readexactly(2)
                if version != 5 or 0 not in await r.readexactly(n):
                    return
                w.write(b"\x05\x00")
                if await r.readexactly(4) != b"\x05\x01\x00\x03":
                    return
                host = (
                    (await r.readexactly((await r.readexactly(1))[0]))
                    .decode("ascii")
                    .lower()
                )
                port = int.from_bytes(await r.readexactly(2), "big")
                reader, upstream = await self.connect(host, port)
                w.write(b"\x05\x00\x00\x01" + bytes(6))
            async with asyncio.timeout(120):
                await asyncio.gather(relay(r, upstream), relay(reader, w))
        except (OSError, UnicodeError, asyncio.IncompleteReadError, RuntimeError):
            # Policy denials and abandoned browser connections close this tunnel only.
            w.close()
        finally:
            w.close()
            if upstream:
                upstream.close()

    def prepare(self) -> Path:
        directory = self.directory
        for folder in (directory / "bridge", directory / "profile"):
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chown(folder, 11001, 11001)
        path = directory / "bridge/proxy.sock"
        path.unlink(missing_ok=True)
        return path

    async def launch(self) -> None:
        await self.stop_container()
        directory = self.directory
        path = await asyncio.to_thread(self.prepare)
        self.proxy = await asyncio.start_unix_server(self.tunnel, path)
        os.chown(path, 11001, 11001)
        await containers.docker(
            "run",
            "-d",
            "--rm",
            # Chromium shares page memory through /tmp here, and a page crashes
            # once it is full. What it uses counts against the memory limit.
            *containers.sandbox(scratch="256m"),
            "--name",
            self.name,
            "--label",
            "dqx-next-computer=true",
            "-v",
            f"{directory}/profile:/profile",
            "-v",
            f"{directory}/bridge:/bridge",
            IMAGE,
        )
        async with asyncio.timeout(30):
            for _ in range(300):
                if await asyncio.to_thread((directory / "bridge/browser.sock").exists):
                    return
                await asyncio.sleep(0.1)
            raise TimeoutError

    async def stop_container(self) -> None:
        self.approved.clear()
        self.failures = 0
        filters = (
            "--filter",
            "label=dqx-next-computer=true",
            "--filter",
            "name=^/" + self.name + "$",
        )
        if ids := await containers.docker("ps", "-aq", *filters):
            running = (await containers.docker("ps", "-q", *filters)).splitlines()
            for container_id in ids.splitlines():
                if container_id in running:
                    await containers.cleanup("stop", "-t", "6", container_id)
                await containers.cleanup("rm", "-f", container_id)
            async with asyncio.timeout(10):
                while True:
                    if not await containers.docker("ps", "-aq", *filters):
                        break
                    await asyncio.sleep(0.1)
        await asyncio.to_thread(
            (self.directory / "bridge/browser.sock").unlink, missing_ok=True
        )

    async def stop(self) -> None:
        if self.proxy:
            self.proxy.close()
            self.proxy = None
        await self.stop_container()

    async def execute(self, hosts: list[str], action: Data) -> Data:
        async with self.lock:
            self.deadline = asyncio.get_running_loop().time() + 300
            try:
                if not self.proxy:
                    await self.launch()
                # The gate approves off-list opens before execution. A Browser
                # is rebuilt on each Run, but grants live with this container.
                if action["action"] == "open":
                    host = urlsplit(action["url"]).hostname
                    if host and host not in hosts:
                        self.approved.add(host)
                message = action | {"hosts": sorted(self.approved.union(hosts))}
                r, w = await asyncio.open_unix_connection(
                    self.directory / "bridge/browser.sock", limit=REPLY_LIMIT
                )
                try:
                    w.write(json.dumps(message).encode() + b"\n")
                    await w.drain()
                    result = json.loads(await asyncio.wait_for(r.readline(), 30))
                finally:
                    w.close()
            except (OSError, ValueError, RuntimeError):
                await self.stop()
                raise
            # A broken browser can keep answering over a healthy socket.
            # Retire it for the next action without replaying this one.
            self.failures = self.failures + 1 if result.get("actionFailed") else 0
            if self.failures >= 3:
                await self.stop()
            return result


async def serve(fixture_port: int | None = None) -> None:
    browsers: dict[str, BotBrowser] = {}
    desks = asyncio.Semaphore(2)
    project_lock = asyncio.Lock()

    async def control(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await asyncio.wait_for(r.readline(), 5))
            if not isinstance(request, dict):
                raise TypeError
            if request.get("desk") is True:
                try:
                    # DQX forgets a window when it hangs up, but the slot frees
                    # only once that container is gone: GRACE, then a docker rm.
                    async with asyncio.timeout(2 * GRACE):
                        await desks.acquire()
                except TimeoutError:
                    print("Desk limit reached", file=sys.stderr, flush=True)
                    return
                try:
                    await desk(r, w)
                finally:
                    desks.release()
                return
            if "project" in request:
                async with project_lock:
                    reply = await projects.execute(
                        request["project"], request["action"]
                    )
            else:
                name = request["bot"]
                if not re.fullmatch("[a-z][a-z0-9-]{0,31}", name):
                    raise ValueError
                browser = browsers.setdefault(name, BotBrowser(name, fixture_port))
                reply = await browser.execute(request["hosts"], request["action"])
            w.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
            await w.drain()
        except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
            print("Control failed", type(exc).__name__, file=sys.stderr, flush=True)
        finally:
            w.close()

    # A broker that died left its desks running with no client attached.
    try:
        leftovers = await containers.docker(
            "ps", "-aq", "--filter", "label=dqx-next-desk=true"
        )
        for container_id in leftovers.splitlines():
            await containers.cleanup("rm", "-f", container_id)
    except RuntimeError:
        # Bot browsers must still start. Their own launch reports docker errors.
        print("Desk sweep failed", file=sys.stderr, flush=True)
    await asyncio.to_thread(SOCKET.unlink, missing_ok=True)
    server = await asyncio.start_unix_server(control, SOCKET, limit=REQUEST_LIMIT)
    import grp

    os.chown(SOCKET, 0, grp.getgrnam("dqx-next").gr_gid)
    await asyncio.to_thread(SOCKET.chmod, 0o660)
    async with server, gateway.listen(SOCKET):
        while True:
            await asyncio.sleep(10)
            for browser in list(browsers.values()):
                if (
                    not browser.lock.locked()
                    and browser.deadline < asyncio.get_running_loop().time()
                ):
                    async with browser.lock:
                        await browser.stop()
                    browsers.pop(browser.bot)


if __name__ == "__main__":
    asyncio.run(serve())
