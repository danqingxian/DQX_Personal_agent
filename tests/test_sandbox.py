import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from dqx.hands import sandbox
from dqx.hands.sandbox import Sandbox
from dqx.runtime.types import Replay, ToolCall, ToolOutcome


def call(name: str, **args: str) -> ToolCall:
    return ToolCall("execution", "turn", "id", name, args, Replay.NEVER)


async def test_cli_isolates_command_and_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_capacity", lambda _: 32 * 1024 * 1024)
    process = Mock(spec=asyncio.subprocess.Process)
    process.stdout = asyncio.StreamReader()
    process.stdout.feed_data(b"failed")
    process.stdout.feed_eof()
    process.returncode = process.wait.return_value = 3
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("DQX_HOST_ONLY", "private")
    tools = Sandbox(tmp_path / "workspace")
    assert tools.replay("shell") is tools.replay("python") is Replay.NEVER
    command = "echo 'hello'; exit 3"
    result = await tools.start(call("shell", command=command))
    assert result == ToolOutcome("failed", True)
    args = spawn.call_args.args
    assert args[:2] == ("docker", "run")
    assert args[-4:] == ("python:3.12-alpine", "sh", "-c", command)
    assert "DQX_HOST_ONLY" not in spawn.call_args.kwargs["env"]
    assert {"--pull=never", "--read-only", "--network=none", "--cap-drop=ALL"} <= set(
        args
    )
    assert {
        "--cpus=0.5",
        "--memory=128m",
        "--memory-swap=128m",
        "--pids-limit=32",
        "--ulimit=fsize=16777216:16777216",
        "--security-opt=no-new-privileges",
        "--ipc=none",
        "--log-driver=none",
    } <= set(args)
    monkeypatch.setattr(sandbox, "_capacity", lambda _: sandbox._CAPACITY + 1)
    assert (await tools.start(call("shell", command="pwd"))).is_error
    assert args.count("--mount") == 1
    assert "dst=/workspace" in args[args.index("--mount") + 1]
    assert "0" not in args[args.index("--user") + 1].split(":")
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    assert (await Sandbox(link).start(call("python", code="pass"))).is_error
    assert (await tools.start(call("shell", command="ls", extra="no"))).is_error
    spawn.assert_awaited_once()


@pytest.mark.parametrize("stop", ["timeout", "cancel", "output"])
async def test_stopping_cli_also_removes_the_named_container(
    stop: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_capacity", lambda _: 32 * 1024 * 1024)
    process = Mock(spec=asyncio.subprocess.Process)
    process.returncode = None
    process.stdout = asyncio.StreamReader()
    remove = Mock(spec=asyncio.subprocess.Process)
    remove.returncode = 0
    remove.communicate.return_value = (b"", None)
    started = asyncio.Event()

    def launch(*args: str, **kwargs: object) -> Mock:
        started.set()
        return process if args[1] == "run" else remove

    spawn = AsyncMock(side_effect=launch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    if stop == "output":
        process.stdout.feed_data(b"x" * (sandbox._OUTPUT + 1))
    elif stop == "timeout":
        monkeypatch.setattr(sandbox, "_TIMEOUT", 0)
    task = asyncio.create_task(Sandbox(tmp_path).start(call("python", code="pass")))
    async with asyncio.timeout(2):
        if stop == "cancel":
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).is_error
    process.kill.assert_called_once()
    run, cleanup = spawn.await_args_list
    name = run.args[run.args.index("--name") + 1]
    assert cleanup.args == ("docker", "rm", "--force", name)


@pytest.mark.skipif(
    os.getenv("DQX_SANDBOX_TEST") != "1", reason="requires local Docker"
)
async def test_real_container_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQX_HOST_ONLY", "private")
    root = Path(os.environ.get("DQX_SANDBOX_TEST_DIR", str(tmp_path))) / "workspace"
    root.mkdir(mode=0o700)
    tools = Sandbox(root)
    code = """
import os, socket
from pathlib import Path
assert os.getuid() and os.getgid()
assert 'DQX_HOST_ONLY' not in os.environ
assert not any(v for k, v in os.environ.items() if k.lower().endswith('_proxy'))
assert {name for _, name in socket.if_nameindex()} == {'lo'}
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
assert int(status['CapEff'], 16) == 0 and int(status['NoNewPrivs']) == 1
group = Path('/sys/fs/cgroup')
quota, period = (group / 'cpu.max').read_text().split()
assert int(quota) * 2 <= int(period)
assert int((group / 'memory.max').read_text()) <= 128 * 1024 * 1024
assert int((group / 'pids.max').read_text()) <= 32
try:
    Path('/tmp/outside').write_text('forbidden')
except OSError:
    pass
else:
    raise AssertionError('writable root')
import errno
stat=os.statvfs('.')
assert stat.f_blocks*stat.f_frsize<=64*1024*1024
Path('result').write_text('ok')
try:
    for i in range(70):
        Path('fill'+str(i)).write_bytes(b'x'*1024*1024)
except OSError as exc:
    assert exc.errno in (errno.EDQUOT,errno.ENOSPC)
else:
    raise AssertionError('unlimited disk')
finally:
    for f in Path('.').glob('fill*'):
        f.unlink()
"""
    result = await tools.start(call("python", code=code))
    assert not result.is_error, result.content
    assert (root / "result").read_text() == "ok"
    assert await tools.start(call("shell", command="cat result")) == ToolOutcome("ok")
