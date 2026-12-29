import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from dqx.runtime.types import Replay, ToolCall, ToolOutcome

_TOOLS = {"shell": ("command", "sh"), "python": ("code", "python")}
_TIMEOUT = 20
_OUTPUT = 64 * 1024
_CAPACITY = 64 * 1024 * 1024


def _capacity(path: Path) -> int:
    fs = os.statvfs(path)
    return fs.f_blocks * fs.f_frsize


# Docker can inject authenticated proxies from its client configuration.
_NO_PROXIES = [
    f"--env={key}="
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY")
    for key in (var, var.lower())
]


def _mount(workspace: Path) -> tuple[str, str]:
    uid, gid = os.geteuid() or 65534, os.getegid() or 65534
    try:
        workspace.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if workspace.is_symlink() or not workspace.is_dir():
            raise ValueError("Invalid workspace")
    path = workspace.resolve(strict=True)
    if not path.name or any(c in str(path) for c in ',"\r\n'):
        raise ValueError("Invalid bind mount")
    # A per-file ulimit cannot bound a directory. Require a bounded
    # backing volume, including for commands running between quota checks.
    if _capacity(path) > _CAPACITY:
        raise ValueError("Workspace volume exceeds disk quota")
    if os.geteuid() == 0:
        os.chown(path, uid, gid, follow_symlinks=False)
        os.chmod(path, 0o700)
    return (
        f"type=bind,src={path},dst=/workspace,bind-recursive=disabled",
        f"{uid}:{gid}",
    )


async def _docker(*args: str) -> asyncio.subprocess.Process:
    keys = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
    return await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={key: os.environ[key] for key in keys if key in os.environ},
    )


async def _remove(process: asyncio.subprocess.Process, name: str) -> None:
    # Killing the attached CLI alone does not stop the daemon's container.
    with suppress(ProcessLookupError):
        process.kill()
    await process.communicate()
    remove = await _docker("rm", "--force", name)
    try:
        async with asyncio.timeout(5):
            output, _ = await remove.communicate()
        if remove.returncode and b"No such container" not in output:
            logging.getLogger(__name__).warning("Could not remove sandbox %s", name)
    except TimeoutError:
        with suppress(ProcessLookupError):
            remove.kill()
        await remove.wait()
        logging.getLogger(__name__).warning("Sandbox removal timed out for %s", name)


class Sandbox:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.definitions: list[dict[str, Any]] = [
            {
                "name": name,
                "description": f"Run {name} in /workspace without network access.",
                "input_schema": {
                    "type": "object",
                    "properties": {key: {"type": "string"}},
                    "required": [key],
                    "additionalProperties": False,
                },
            }
            for name, (key, _) in _TOOLS.items()
        ]

    def replay(self, name: str) -> Replay:
        return Replay.NEVER

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name not in _TOOLS:
            return ToolOutcome("Unknown sandbox tool", True)
        key, program = _TOOLS[call.name]
        code = call.arguments.get(key)
        if len(call.arguments) != 1 or not isinstance(code, str) or not code.strip():
            return ToolOutcome("Invalid sandbox arguments", True)
        name = f"dqx-{uuid4().hex}"
        try:
            mount, user = await asyncio.to_thread(_mount, self.workspace)
            process = await _docker(
                "run",
                "--rm",
                "--name",
                name,
                "--pull=never",
                "--network=none",
                *_NO_PROXIES,
                "--read-only",
                "--ipc=none",
                "--log-driver=none",
                "--user",
                user,
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--cpus=0.5",
                "--memory=128m",
                "--memory-swap=128m",
                "--pids-limit=32",
                "--ulimit=fsize=16777216:16777216",
                "--mount",
                mount,
                "--workdir=/workspace",
                "python:3.12-alpine",
                program,
                "-c",
                code,
            )
        except (OSError, ValueError) as exc:
            return ToolOutcome(f"Cannot start sandbox ({type(exc).__name__})", True)
        try:
            async with asyncio.timeout(_TIMEOUT):
                assert process.stdout
                try:
                    await process.stdout.readexactly(_OUTPUT + 1)
                except asyncio.IncompleteReadError as end:
                    status = await process.wait()
                    output = end.partial.decode(errors="replace")
                    return ToolOutcome(output or f"Exit {status}", status != 0)
                return ToolOutcome("Sandbox output limit exceeded", True)
        except TimeoutError:
            return ToolOutcome("Sandbox timed out", True)
        finally:
            if process.returncode is None:
                await _remove(process, name)
