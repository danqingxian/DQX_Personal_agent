"""The owner's desk reaches a throwaway, network-less container through control.sock."""

import asyncio
import itertools
import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, call

import pytest

from computer import broker, containers

DESK = b'{"desk": true}\n'
OPEN = b'{"action": "open", "kind": "osaka", "user": false}\n'
# Stands in for desk.cjs: one reply per command line, then a word on stdin EOF.
CONTAINER = """
import sys, time
while line := sys.stdin.readline():
    sys.stdout.write(line)
    sys.stdout.flush()
sys.stdout.write("stdin closed\\n")
sys.stdout.flush()
if sys.argv[1:] == ["linger"]:
    time.sleep(20)
"""
SWEEP = call("ps", "-aq", "--filter", "label=dqx-next-desk=true")


@dataclass
class Fake:
    path: Path
    docker: AsyncMock
    runs: list[tuple[str, ...]] = field(default_factory=list)
    processes: dict[str, asyncio.subprocess.Process] = field(default_factory=dict)
    linger: bool = False

    def name(self, run: tuple[str, ...]) -> str:
        return run[run.index("--name") + 1]


@pytest.fixture
async def fake(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Fake]:
    spawn = asyncio.create_subprocess_exec
    # What docker ps gives the startup sweep, unless a test parametrises it.
    sweep: str | RuntimeError = getattr(request, "param", "crashed-desk")

    async def docker(*args: str) -> str:
        if args[0] == "ps":
            if isinstance(sweep, RuntimeError):
                raise sweep
            return sweep
        if args[:2] == ("rm", "-f") and args[2] in state.processes:
            state.processes[args[2]].kill()
        return ""

    async def run(
        *args: str, stdin: int, stdout: int, stderr: int
    ) -> asyncio.subprocess.Process:
        state.runs.append(args)
        extra = ["linger"] if state.linger else []
        process = await spawn(
            sys.executable,
            "-c",
            CONTAINER,
            *extra,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )
        state.processes[state.name(args)] = process
        return process

    with TemporaryDirectory() as folder:
        state = Fake(Path(folder) / "control.sock", AsyncMock(side_effect=docker))
        monkeypatch.setattr("computer.broker.SOCKET", state.path)
        monkeypatch.setattr("computer.containers.docker", state.docker)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", run)
        monkeypatch.setattr(os, "chown", Mock())
        monkeypatch.setattr("grp.getgrnam", Mock(return_value=Mock(gr_gid=0)))
        server = asyncio.create_task(broker.serve())
        try:
            for _ in range(500):
                if state.path.exists():
                    break
                await asyncio.sleep(0.01)
            yield state
        finally:
            # The server waits for open sessions, which end with their container.
            for process in state.processes.values():
                if process.returncode is None:
                    process.kill()
                await asyncio.wait_for(process.wait(), 5)
            server.cancel()
            # A session that outlives its container must fail the test, not hang it.
            await asyncio.wait_for(asyncio.gather(server, return_exceptions=True), 5)


async def open_desk(
    path: Path,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    r, w = await asyncio.open_unix_connection(path)
    w.write(DESK + OPEN)
    await w.drain()
    assert await r.readline() == OPEN
    return r, w


# Every test runs under asyncio.timeout(10): a broken relay fails, never hangs.
async def test_desk_runs_networkless_without_mounts_and_exits_on_eof(
    fake: Fake,
) -> None:
    async with asyncio.timeout(10):
        _, w = await open_desk(fake.path)
        (run,) = fake.runs
        assert run[:3] == ("/usr/bin/docker", "run", "-i")
        assert run[3 : 4 + len(containers.sandbox())] == ("--rm", *containers.sandbox())
        assert ("--network", "none") in itertools.pairwise(run)
        assert ("--label", "dqx-next-desk=true") in itertools.pairwise(run)
        assert "dqx-next-computer=true" not in run
        assert not {"-v", "--volume", "--mount"} & set(run)
        assert "-e" in run and "DQX_DESK_CONTAINER=1" in run
        name = fake.name(run)
        assert name.startswith("dqx-next-desk-") and len(name) > len("dqx-next-desk-")
        assert run[run.index(broker.IMAGE) :] == (
            broker.IMAGE,
            "node",
            "desk/desk.cjs",
            "/app/node_modules/playwright-core",
            "/usr/bin/chromium",
        )
        # A client that leaves without a word still closes the desk's stdin.
        w.close()
        await w.wait_closed()
        assert await fake.processes[name].wait() == 0
        assert fake.docker.await_args_list == [SWEEP, call("rm", "-f", "crashed-desk")]


async def test_container_exit_closes_the_client(fake: Fake) -> None:
    async with asyncio.timeout(10):
        r, w = await open_desk(fake.path)
        (process,) = fake.processes.values()
        process.kill()
        assert await r.read() == b""
        w.close()


async def test_third_desk_waits_for_a_slot_then_is_refused(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("computer.broker.GRACE", 0.1)
    async with asyncio.timeout(10):
        # Hold both clients: a collected StreamWriter closes its connection.
        held = [await open_desk(fake.path), await open_desk(fake.path)]
        r, w = await asyncio.open_unix_connection(fake.path)
        w.write(DESK + OPEN)
        assert await r.read() == b""
        w.close()
        assert len(fake.runs) == 2
        for _, client in held:
            client.close()


async def test_closing_a_desk_lets_the_next_one_open_right_away(
    fake: Fake, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The closed desk's container outlives its client by GRACE, then rm -f.
    monkeypatch.setattr("computer.broker.GRACE", 1.0)
    fake.linger = True
    async with asyncio.timeout(10):
        _, first = await open_desk(fake.path)
        _, second = await open_desk(fake.path)
        first.close()
        _, third = await open_desk(fake.path)
        (closed, *_) = fake.runs
        assert call("rm", "-f", fake.name(closed)) in fake.docker.await_args_list
        assert len(fake.runs) == 3
        assert fake.processes[fake.name(fake.runs[1])].returncode is None
        # Its slot freed only after the broker logged how the container ended.
        assert "Desk exited -9" in capsys.readouterr().err
        second.close()
        third.close()


@pytest.mark.parametrize("line", [b'{"desk": 1}\n', b'[{"desk": true}]\n'])
async def test_invalid_first_line_starts_nothing(fake: Fake, line: bytes) -> None:
    async with asyncio.timeout(10):
        r, w = await asyncio.open_unix_connection(fake.path)
        w.write(line + OPEN)
        assert await r.read() == b""
        w.close()
    assert not fake.runs
    assert fake.docker.await_args_list == [SWEEP, call("rm", "-f", "crashed-desk")]


# A failed sweep of leftover desks must not keep bot browsers down.
@pytest.mark.parametrize(
    "fake",
    ["crashed-desk", RuntimeError("daemon down")],
    ids=["swept", "sweep-failed"],
    indirect=True,
)
async def test_bot_requests_still_reach_their_own_browser(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = AsyncMock(return_value={"text": "JD"})
    monkeypatch.setattr(broker.BotBrowser, "execute", execute)
    async with asyncio.timeout(10):
        r, w = await asyncio.open_unix_connection(fake.path)
        w.write(
            b'{"bot": "iris", "hosts": ["jobs.test"], "action": {"action": "read"}}\n'
        )
        assert await r.read() == b'{"text": "JD"}\n'
        w.close()
    execute.assert_awaited_once_with(["jobs.test"], {"action": "read"})
    assert not fake.runs


async def test_the_bot_browser_keeps_its_docker_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A short root: macOS caps unix socket paths near 104 bytes.
    with TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        monkeypatch.setattr("computer.containers.ROOT", root)
        monkeypatch.setattr(os, "chown", Mock())

        async def docker(*args: str) -> str:
            if args[0] == "run":
                (root / "iris/bridge/browser.sock").touch()
            return ""

        run = AsyncMock(side_effect=docker)
        monkeypatch.setattr("computer.containers.docker", run)
        computer = broker.BotBrowser("iris")
        async with asyncio.timeout(10):
            try:
                await computer.launch()
            finally:
                await computer.stop()
    # Written out by hand: the shared flags must not change this container.
    (launched,) = (c.args for c in run.await_args_list if c.args[0] == "run")
    assert launched == (
        "run",
        "-d",
        "--rm",
        "--init",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:size=256m",
        "--memory",
        "700m",
        "--cpus",
        "1",
        "--pids-limit",
        "180",
        "--name",
        "dqx-next-computer-iris",
        "--label",
        "dqx-next-computer=true",
        "-v",
        f"{root}/iris/profile:/profile",
        "-v",
        f"{root}/iris/bridge:/bridge",
        "dqx-next-browser:current",
    )
