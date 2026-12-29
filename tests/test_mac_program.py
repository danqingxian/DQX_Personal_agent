"""The Mac program against DQX's real link Host over the loopback relay. The crash points
and the folder lock run the real command line in a child."""

import asyncio
import os
import secrets
import signal
import stat
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from computer.mac.codex import Setup
from computer.mac.program import BUSY, TOOLS, Busy, Home, PairingFailed, Program, Tool
from dqx.link.host import Host
from dqx.link.keys import b64u, device_id, generate
from dqx.link.pairing import Offer, pairing_uri
from dqx.link.relay import Offline
from dqx.link.server import Relay
from dqx.link.tunnel import RemoteError
from dqx.runtime.crash import KILLED
from tests.fake_link import Paired
from tests.test_link import FAST, running, until

ROOT = Path(__file__).resolve().parent.parent
NOOP = TOOLS["noop"].definition


def test_noop_has_exactly_the_keys_dqx_accepts() -> None:
    """DQX refuses a manifest with a missing or extra key at any level."""
    assert NOOP == {
        "name": "noop",
        "description": NOOP["description"],
        "input_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "replay": "safe",
        "rule": {
            "clean": "allow",
            "tainted": "allow",
            "outward": False,
            "reads_external": False,
        },
    }


def no_codex(folder: Path) -> Setup:
    """A Mac without codex-acp, whatever this machine has installed."""
    return Setup(None, folder / "codex.sock", folder / "DQX")


async def test_the_mac_is_called_mac_and_says_how_to_get_codex(tmp_path: Path) -> None:
    # The host name can be a work asset tag, and DQX would keep it for good.
    program = Program(
        Home(tmp_path), lambda _: None, codex=no_codex(tmp_path), now=time.time
    )
    [runner] = (await program.manifest())["runners"]
    assert await program.manifest() == {
        "v": 1,
        "name": "Mac",
        "tools": [NOOP],
        "runners": [runner],
    }
    assert runner["id"] == "codex" and runner["available"] is False
    assert "npm i -g @agentclientprotocol/codex-acp@2.16.1" in runner["hint"]


@pytest.fixture
async def relay() -> AsyncIterator[Relay]:
    relay = Relay()
    await relay.start()
    yield relay
    await relay.stop()


class DQX:
    """DQX's end: a link Host that records every call the Mac makes."""

    def __init__(self, relay: Relay) -> None:
        self.relay = relay
        self.identity = generate()
        self.id = device_id(self.identity.public)
        self.paired = Paired()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # How many more hellos to refuse, as a DQX that reads another manifest version.
        self.refuse = 0
        self.host = Host(
            relay.url,
            self.identity,
            b64u(secrets.token_bytes(32)),
            self.paired,
            self._handle,
            lambda device, online: None,
            name="dqx",
            retry=FAST,
        )

    def uri(self, code: str | None = None) -> str:
        code = code or self.paired.code.open()[0]
        offer = Offer(self.relay.url, self.id, self.identity.public, code, "dqx")
        return pairing_uri(offer)

    @property
    def mac(self) -> str:
        [mac] = self.paired.keys
        return mac

    def told(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == method]

    async def ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self.host.call(self.mac, method, params, 8)

    async def _handle(
        self, peer: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "computer.hello" and self.refuse:
            self.refuse -= 1
            raise RemoteError("INVALID_MANIFEST", "DQX reads manifest version 2")
        if method == "computer.revoke":
            self.paired.revoke(peer)
            # After the answer is on its way, as DQX would.
            asyncio.get_running_loop().call_later(0.1, self.host.drop, peer)
        return {}


class Mac:
    """The owner's Mac: its home folder, and tools that count their runs. `slow` (safe to
    run twice) and `careful` (never) wait until `release` is set."""

    def __init__(self, folder: Path) -> None:
        self.home = Home(folder / "home")
        self.home.prepare()
        self.statuses: list[str] = []
        self.runs = {"noop": 0, "slow": 0, "careful": 0}
        self.release = asyncio.Event()

    def program(self, serving: bool = False) -> Program:
        """A program as the app starts it: only `run` reports its status."""
        careful = NOOP | {"name": "careful", "replay": "never"}
        return Program(
            self.home,
            self.statuses.append if serving else lambda _: None,
            tools={
                "noop": Tool(NOOP, self._counted("noop")),
                "slow": Tool(NOOP | {"name": "slow"}, self._counted("slow")),
                "careful": Tool(careful, self._counted("careful")),
            },
            codex=no_codex(self.home.path),
            now=time.time,
            retry=FAST,
            name="MacBook",
        )

    def online(self) -> bool:
        return self.statuses[-1:] == ["online"]

    def _counted(
        self, name: str
    ) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
        async def run(arguments: dict[str, Any]) -> dict[str, Any]:
            self.runs[name] += 1
            if name != "noop":
                await self.release.wait()
            return {"content": name, "is_error": False}

        return run


def tool(id: str, name: str = "noop", wait: float = 5) -> dict[str, Any]:
    params = {"name": name, "arguments": {}}
    return {"id": id, "kind": "tool", "params": params, "wait": wait}


def done(name: str = "noop") -> dict[str, Any]:
    return {"state": "done", "result": {"content": name, "is_error": False}}


async def test_pair_hello_then_a_tool_runs_once_and_a_repeat_returns_the_stored_result(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        assert mac.home.dqx() is not None and len(dqx.paired.keys) == 1
        assert dqx.paired.names == {dqx.mac: "MacBook"}
        for path, mode in (
            (mac.home.path, 0o700),
            (mac.home.identity, 0o600),
            (mac.home.pairing, 0o600),
        ):
            assert stat.S_IMODE(path.stat().st_mode) == mode
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
            assert mac.statuses == ["connecting", "online"]
            assert dqx.calls[0][0] == "computer.hello"
            [hello] = dqx.told("computer.hello")
            assert [tool["name"] for tool in hello["manifest"]["tools"]] == [
                "noop",
                "slow",
                "careful",
            ]
            assert await dqx.ask("work.start", tool("call-1")) == done()
            # The same params in another order, and another wait, are the same ask.
            reordered = dict(reversed(list(tool("call-1", wait=0).items())))
            assert await dqx.ask("work.start", reordered) == done()
            assert await dqx.ask("work.get", {"id": "call-1"}) == done()
            assert await dqx.ask("work.get", {"id": "call-2"}) == {"state": "missing"}
            changed = tool("call-1") | {
                "params": {"name": "noop", "arguments": {"a": 1}}
            }
            with pytest.raises(RemoteError) as conflict:
                await dqx.ask("work.start", changed)
            assert conflict.value.code == "CONFLICT"
            for bad in (
                tool("call-3") | {"kind": "job"},
                tool("call-3", name="read_file"),
                tool("call-3", wait=61),
                tool("call-3") | {"params": {"name": "noop"}},
                tool("call-3") | {"params": {"name": "noop", "arguments": [], "x": 1}},
                {"kind": "tool", "params": {}},
            ):
                with pytest.raises(RemoteError) as invalid:
                    await dqx.ask("work.start", bad)
                assert invalid.value.code == "INVALID_PARAMS"
            assert await dqx.ask("work.get", {"id": "call-3"}) == {"state": "missing"}
            with pytest.raises(RemoteError) as unknown:
                await dqx.ask("files.read", {"path": "~/.ssh"})
            assert unknown.value.code == "UNKNOWN_METHOD"
            assert mac.runs["noop"] == 1


async def test_work_survives_a_drop_and_a_re_ask_attaches_to_it(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(20), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
            running_ = {"state": "running"}
            assert await dqx.ask("work.start", tool("slow-1", "slow", 0)) == running_
            await relay.stop()
            await until(lambda: mac.statuses[-1] == "offline")
            await relay.start()
            await until(lambda: len(dqx.told("computer.hello")) == 2 and mac.online())
            assert await dqx.ask("work.start", tool("slow-1", "slow", 0)) == running_
            mac.release.set()
            assert await dqx.ask("work.start", tool("slow-1", "slow")) == done("slow")
            assert mac.runs["slow"] == 1
            await until(lambda: {"id": "slow-1"} in dqx.told("work.done"))


async def test_a_restart_marks_unfinished_work_lost_and_only_safe_tools_run_again(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(20), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
            for name in ("slow", "careful"):
                started = await dqx.ask("work.start", tool(name, name, 0))
                assert started == {"state": "running"}
            await until(lambda: mac.runs["slow"] == mac.runs["careful"] == 1)
        # The program stopped as on SIGTERM; a new one starts on the same home.
        async with running(mac.program(serving=True).run()):
            await until(lambda: len(dqx.told("computer.hello")) == 2 and mac.online())
            assert await dqx.ask("work.get", {"id": "careful"}) == {"state": "lost"}
            mac.release.set()
            assert await dqx.ask("work.start", tool("careful", "careful")) == {
                "state": "lost"
            }
            assert await dqx.ask("work.start", tool("slow", "slow")) == done("slow")
            assert mac.runs == {"noop": 0, "slow": 2, "careful": 1}


async def test_cancel_stops_work_and_the_stop_is_kept(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
            await dqx.ask("work.start", tool("slow-1", "slow", 0))
            await until(lambda: mac.runs["slow"] == 1)
            stopped = {"state": "stopped"}
            assert await dqx.ask("work.cancel", {"id": "slow-1"}) == stopped
            mac.release.set()
            assert await dqx.ask("work.start", tool("slow-1", "slow")) == stopped
            assert await dqx.ask("work.cancel", {"id": "nothing"}) == {
                "state": "missing"
            }
            assert await dqx.ask("work.start", tool("call-1")) == done()
            assert await dqx.ask("work.cancel", {"id": "call-1"}) == done()
            assert mac.runs["slow"] == 1


async def test_a_refused_hello_says_so_and_keeps_asking(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        dqx.refuse = 2
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
        assert mac.statuses[:3] == ["connecting", "refused", "online"]
        assert len(dqx.told("computer.hello")) == 3


async def test_when_dqx_revokes_the_mac_it_stops_and_keeps_its_files(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(8), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        program = mac.program(serving=True)
        async with running(program.run()) as [serving]:
            await until(mac.online)
            paired = dqx.mac
            dqx.paired.revoke(paired)
            dqx.host.drop(paired)
            await serving
        assert mac.statuses[-1] == "revoked"
        # The relay says "revoked" in a frame nobody signs, so it could be a lie: only
        # the owner deletes the key, with forget.
        assert mac.home.identity.exists() and mac.home.dqx() is not None
        assert mac.home.log.exists()
        # DQX already refuses this key, so forget ends without waiting out its timeout.
        assert not await mac.program().forget(timeout=10)
        assert not mac.home.identity.exists() and mac.home.dqx() is None


async def test_forget_tells_dqx_first_then_deletes_the_key(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        paired = dqx.mac
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
        # The app stops `run` before it starts `forget`.
        assert await mac.program().forget()
        assert [name for name, _ in dqx.calls[-2:]] == [
            "computer.hello",
            "computer.revoke",
        ]
        assert paired in dqx.paired.revoked
        assert not mac.home.identity.exists() and mac.home.dqx() is None
        assert not await mac.program().forget()


async def test_forget_without_dqx_still_deletes_the_key(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15):
        async with running(dqx.host.run()):
            await mac.program().pair(dqx.uri())
        assert not await mac.program().forget(timeout=0.5)
        assert not mac.home.identity.exists() and mac.home.dqx() is None


async def test_pairing_is_refused_with_a_reason(relay: Relay, tmp_path: Path) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    async with asyncio.timeout(15):
        with pytest.raises(PairingFailed, match="连不上"):
            await mac.program().pair(dqx.uri(), timeout=0.5)
        async with running(dqx.host.run()):
            with pytest.raises(PairingFailed, match="配对链接"):
                await mac.program().pair("https://example.com/pair")
            with pytest.raises(PairingFailed, match="配对码"):
                await mac.program().pair(dqx.uri("not-the-code"))
            assert mac.home.dqx() is None and not dqx.paired.keys
            await mac.program().pair(dqx.uri())
            with pytest.raises(PairingFailed, match="已经配对"):
                await mac.program().pair(dqx.uri())


async def test_one_program_at_a_time_holds_the_mac(
    relay: Relay, tmp_path: Path
) -> None:
    dqx, mac = DQX(relay), Mac(tmp_path)
    env = os.environ | {"DQX_COMPUTER_HOME": str(mac.home.path)}
    async with asyncio.timeout(20), running(dqx.host.run()):
        await mac.program().pair(dqx.uri())
        async with running(mac.program(serving=True).run()):
            await until(mac.online)
            second = mac.program()
            for attempt in (second.run(), second.pair(dqx.uri()), second.forget()):
                with pytest.raises(Busy, match=BUSY):
                    await attempt
            for command, said in (
                (["forget"], BUSY),
                (["run"], '{"status": "busy"}'),
            ):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "computer.mac",
                    *command,
                    cwd=ROOT,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await process.communicate()
                assert process.returncode == 1 and said in out.decode()
            assert mac.home.dqx() is not None and mac.online()


async def _lines_until(process: asyncio.subprocess.Process, wanted: bytes) -> None:
    assert process.stdout is not None
    while True:
        line = await process.stdout.readline()
        assert line, "The program ended before it said so"
        if line.strip() == wanted:
            return


async def _serve(env: dict[str, str]) -> asyncio.subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "computer.mac",
        "run",
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _lines_until(process, b'{"status": "online"}')
    return process


async def test_the_command_line_survives_its_crash_points(
    relay: Relay, tmp_path: Path
) -> None:
    dqx = DQX(relay)
    env = os.environ | {"DQX_COMPUTER_HOME": str(tmp_path / "home")}
    env.pop("DQX_CRASH_AT", None)
    async with asyncio.timeout(40), running(dqx.host.run()):
        pair = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "computer.mac",
            "pair",
            dqx.uri(),
            cwd=ROOT,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        said, _ = await pair.communicate()
        assert pair.returncode == 0 and "配对好了" in said.decode()
        for point in ("work.recorded", "work.finished"):
            process = await _serve(env | {"DQX_CRASH_AT": point})
            with pytest.raises((Offline, TimeoutError)):
                await dqx.ask("work.start", tool(point))
            assert await process.wait() == KILLED
        process = await _serve(env)
        for point in ("work.recorded", "work.finished"):
            assert await dqx.ask("work.get", {"id": point}) == {"state": "lost"}
            # noop is safe to do twice, so a lost noop runs again when asked.
            assert await dqx.ask("work.start", tool(point)) == {
                "state": "done",
                "result": {"content": "ok", "is_error": False},
            }
        process.send_signal(signal.SIGTERM)
        # Windows ends another process without asking it, so it cannot say goodbye.
        assert await process.wait() == (1 if sys.platform == "win32" else 0)
