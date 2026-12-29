"""Run one user-approved job through the local DeepSeek Harness headless CLI."""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from .checkout import agent_summary, sandbox

type Progress = Callable[[str], Awaitable[None]]
_VERSION = "0.3.0-rc.2"
_NEEDS_NODE = "dsh 需要 Node.js 24.22.3 以上的 24.x，或 26.13.1 及以上版本。"
_SEATBELT = "/usr/bin/sandbox-exec"
_ENDPOINT = "https://api.deepseek.com/anthropic"
_TIMEOUT = 900
_FAILED = "DeepSeek Harness 没有交回完整结果，请检查本机配置或网络。"
_TEST = re.compile(
    r"^\s*(?:\S*/)?(?:python[.\d]*(?:\s+-[BIq]+)*\s+-m\s+(?:unittest|pytest)"
    r"|pytest|node\s+--test|(?:npm|pnpm|yarn)\s+(?:run\s+)?test)\b"
)

# dsh's stock workspace-write restricts writes only. Keep its permission and
# approval services, expose only foreground bash and confine every invocation.
_DISABLED = [
    "tool-web",
    "tool-workflow",
    "tool-fs",
    "tool-fs-search",
    "tool-goal",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-subagent-control",
    "tool-agent-team",
    "tool-skill",
    "tool-jobs",
    "tool-todo",
    "tool-pwsh",
    "plugin-manager",
    "agent-instructions",
    "skill-filesystem",
    "upstream-skills",
    "agent-team",
    "session-title-llm",
    "session-log-deepseek",
    "session-projection-cache",
    "session-persistence-jsonl",
    "session-query-sqlite",
    "plugin-package-inventory-deepseek",
    "session-telemetry-otel",
    "session-checkpoint-policy",
    "web-search-deepseek",
    "web-deepseek-api",
    "web-fetch-http",
    "llm-deepseek-account",
    "llm-pi-ai",
]

# The pinned dsh-sandbox-local passes a bwrap-style grant followed by -- bash
# -c <source>. Reject a changed grant or a changed protocol, never eval argv.
_DISPATCH = """
if [[ ( "$PWD" != "$HOME" && "$PWD" != "$HOME"/* ) ||
      $# != 18 || ${12} != '--bind' || ${13} != "$HOME" || ${14} != "$HOME" ||
      ${15} != '--' || ${16} != 'bash' || ${17} != '-c' ]]; then
    echo 'DQX refused sandbox' >&2
    exit 125
fi
exec /bin/bash --noprofile --norc -c "${18}"
"""


@lru_cache(maxsize=8)
def _node_version(binary: Path, _mtime: int) -> tuple[int, ...]:
    # The job catalog refreshes repeatedly. Recheck after a Node upgrade.
    result = subprocess.run(
        [binary, "--version"],
        check=True,
        timeout=4,
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "HOME": "/var/empty"},
    )
    if not re.fullmatch(rb"v\d+\.\d+\.\d+", result.stdout.strip()):
        raise ValueError
    return tuple(map(int, result.stdout.strip()[1:].split(b".")))


def _installation() -> tuple[Path, Path]:
    if sys.platform != "darwin" or not os.access(_SEATBELT, os.X_OK):
        raise RuntimeError("需要支持隔离执行的 Mac 才能使用 DeepSeek Harness。")
    search = os.pathsep.join(
        [p for p in os.get_exec_path() if os.path.isabs(p)]
        + [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    )
    dsh = shutil.which("dsh", path=search)
    node = shutil.which("node", path=search)
    if not dsh:
        raise RuntimeError(f"请在本机安装官方 @deepseek-ai/dsh {_VERSION}。")
    try:
        entry = Path(dsh).resolve(strict=True)
        package = entry.parent.parent
        if entry != package / "lib/bin.js":
            raise ValueError
        info = json.loads((package / "package.json").read_text(encoding="utf-8"))
        if (
            not isinstance(info, dict)
            or info.get("name") != "@deepseek-ai/dsh"
            or info.get("version") != _VERSION
        ):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError(f"当前仅支持官方 npm 安装的 dsh {_VERSION}。") from None
    if not node:
        raise RuntimeError(_NEEDS_NODE)
    try:
        binary = Path(node).resolve(strict=True)
        version = _node_version(binary, binary.stat().st_mtime_ns)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError(_NEEDS_NODE) from None
    if not ((24, 22, 3) <= version < (25,) or version >= (26, 13, 1)):
        found = ".".join(map(str, version))
        raise RuntimeError(f"找到的 Node.js 是 {found}。{_NEEDS_NODE}")
    return binary, entry


def unavailable_reason() -> str:
    """Return an installation hint. DSH credentials stay untouched."""
    try:
        _installation()
    except RuntimeError as exc:
        return str(exc)
    return ""


def available() -> bool:
    """Check for the supported local CLI without opening account settings."""
    return not unavailable_reason()


def _runner(root: Path) -> list[str]:
    return [
        *sandbox(root),
        "/usr/bin/env",
        "-i",
        (
            "PATH=/Library/Developer/CommandLineTools/usr/bin:"
            "/Applications/Xcode.app/Contents/Developer/usr/bin:"
            "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        ),
        f"HOME={root}",
        f"TMPDIR={root}",
        "PYTHONDONTWRITEBYTECODE=1",
        "LANG=en_US.UTF-8",
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        _DISPATCH,
        "dqx-run",
    ]


def _patch(root: Path) -> str:
    # A fresh private profile inherits no user plugins or saved permissions.
    rows = [{"id": name, "disabled": True} for name in _DISABLED]
    return json.dumps(
        [
            *rows,
            {
                "id": "sandbox",
                "config": {
                    "runnerCommand": _runner(root),
                    "runnerFailureSignatures": ["sandbox-exec:", "DQX refused sandbox"],
                },
            },
            {
                "id": "tool-bash",
                "config": {
                    "enableRunInBackground": False,
                    "promoteOnTimeout": False,
                },
            },
            {"id": "agent-loop", "config": {"maxParallelToolCalls": 1}},
            {
                "id": "llm-deepseek",
                "config": {
                    "models": [{"id": "deepseek-flash", "inputModalities": ["text"]}],
                    "maxTokens": 4096,
                    "retryPolicy": {"mode": "normal", "maxRetries": 0},
                },
            },
        ]
    )


def _prepare(directory: Path, home: Path) -> tuple[Path, list[str], dict[str, str]]:
    installation = _installation()
    root = directory.resolve(strict=True)
    account = Path.home() / ".dsh" / ".env"
    if (
        directory.is_symlink()
        or not root.is_dir()
        or not root.name
        or os.path.lexists(root / ".env")
        or any(p.is_relative_to(root) for p in (*installation, home, account.resolve()))
    ):
        raise RuntimeError("请使用不含环境配置的独立项目副本。")
    if not account.is_file() or account.is_symlink():
        raise RuntimeError(
            "请先在 ~/.dsh/.env 单独配置 dsh。DQX 的模型密钥不会交给它。"
        )
    # Probe before dsh can make a paid request. A missing or nested Seatbelt
    # cannot silently turn an engineering job into an unconfined shell.
    probe = subprocess.run(
        [*sandbox(root), "/usr/bin/true"],
        check=False,
        cwd=root,
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    if probe.returncode:
        raise RuntimeError("这台 Mac 无法隔离工程命令，未启动 DeepSeek Harness。")
    # Only dsh opens its own credentials. They never pass through DQX or argv.
    (home / ".env").symlink_to(account)
    patch = home / "rules.yml"
    patch.write_text(_patch(root), encoding="utf-8")
    env = {
        "HOME": str(home),
        "DSH_HOME": str(home),
        "TMPDIR": str(home),
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "SHELL": "/bin/bash",
        "DSH_TELEMETRY_DISABLED": "1",
        "DEEPSEEK_BASE_URL": _ENDPOINT,
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    args = [
        *map(str, installation),
        "headless",
        "--patch",
        str(patch),
        "--json",
        "--permission-mode",
        "workspace-write",
        "--approval-policy",
        "never",
        "-",
    ]
    return root, args, env


async def _report(
    stream: asyncio.StreamReader, root: Path, prompt: str, progress: Progress
) -> str:
    session = None
    summary = None
    pending: dict[str, bool] = {}
    async for line in stream:
        event = json.loads(line)
        if not isinstance(event, dict) or summary is not None:
            raise RuntimeError(_FAILED)
        kind = event.get("type")
        if kind == "error" or (kind == "session" and session is not None):
            raise RuntimeError(_FAILED)
        if session is None:
            session = event.get("sessionId")
            if (
                kind != "session"
                or not isinstance(session, str)
                or not session
                or event.get("cwd") != str(root)
            ):
                raise RuntimeError(_FAILED)
            await progress("DeepSeek Harness 已进入项目副本")
        elif kind == "tool_call":
            call_id = event.get("callId")
            if event.get("tool") != "bash":
                raise RuntimeError("助手请求了授权范围外的工具，已停止。")
            if not isinstance(call_id, str) or not call_id or call_id in pending:
                raise RuntimeError(_FAILED)
            args = event.get("input")
            command = str(args.get("command", "")) if isinstance(args, dict) else ""
            pending[call_id] = bool(_TEST.match(command))
            if pending[call_id]:
                await progress("正在运行项目测试")
            elif re.match(r"\s*(?:cat\s*>|tee\s|sed\s+-i|apply_patch\b)", command):
                await progress("正在写入项目副本")
            elif (
                re.match(r"\s*(?:cat|ls|grep|head|tail|find)\b", command)
                and ">" not in command
            ):
                await progress("正在检查项目文件")
            else:
                await progress("正在项目副本中运行命令")
        elif kind == "tool_result":
            call_id = event.get("callId")
            if call_id not in pending:
                raise RuntimeError(_FAILED)
            if not pending.pop(call_id):
                continue
            result = str(event.get("result", ""))
            if event.get("status") == "error" or re.search(
                r"\[(?:exit code: [1-9]\d*|timed out after \d+ms|killed by signal: \w+)\]\s*$",
                result,
            ):
                await progress("测试命令未通过，已把结果交回助手")
        elif kind == "final":
            reason = event.get("reason")
            if (
                pending
                or not isinstance(reason, dict)
                or event.get("sessionId") != session
            ):
                raise RuntimeError(_FAILED)
            if reason.get("kind") != "completed":
                error = reason.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                if code in ("AUTH", "MISSING_CREDENTIAL", "INVALID_CREDENTIAL"):
                    raise RuntimeError(
                        "请检查 ~/.dsh/.env 中为 dsh 单独配置的账号。DQX 的模型密钥不会交给它。"
                    )
                if code == "QUOTA":
                    raise RuntimeError(
                        "dsh 的独立账户额度不足，请核对余额或换一位助手。"
                    )
                if code == "RATE_LIMIT":
                    raise RuntimeError("DeepSeek 暂时限制了请求频率，请稍后重试。")
                if code == "CONTEXT_WINDOW_EXCEEDED":
                    raise RuntimeError(
                        "内容超出 dsh 模型的上下文长度，请缩小任务或项目范围。"
                    )
                raise RuntimeError(_FAILED)
            summary = agent_summary(event.get("text"), root, prompt)
    if summary is None:
        raise RuntimeError(_FAILED)
    return summary


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        with suppress(TimeoutError):
            async with asyncio.timeout(4):
                await process.communicate()
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.returncode is None:
        await process.communicate()


async def execute(directory: Path, prompt: str, progress: Progress) -> str:
    """Submit one job on stdin. The caller independently verifies any changes."""
    if not prompt.strip():
        raise RuntimeError("请说明这次需要完成的工程任务。")
    try:
        with tempfile.TemporaryDirectory(prefix="dqx-dsh-") as path:
            root, args, env = await asyncio.to_thread(_prepare, directory, Path(path))
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=root,
                env=env,
                start_new_session=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=256 * 1024,
            )
            try:
                async with asyncio.timeout(_TIMEOUT):
                    assert process.stdin and process.stdout
                    process.stdin.write(prompt.encode())
                    await process.stdin.drain()
                    process.stdin.close()
                    summary = await _report(process.stdout, root, prompt, progress)
                    if await process.wait():
                        raise RuntimeError(_FAILED)
                    return summary
            finally:
                await _stop(process)
    except TimeoutError:
        raise RuntimeError("DeepSeek Harness 等待超时，已停止本次委派。") from None
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        raise RuntimeError(_FAILED) from None
