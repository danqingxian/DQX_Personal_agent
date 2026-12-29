"""Run one local Codex task on an authorized, disposable project copy."""

import asyncio
import json
import os
import re
import shutil
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from .checkout import agent_summary

type Progress = Callable[[str], Awaitable[None]]

_TIMEOUT = 15 * 60
_TOOLS = (
    "/Library/Developer/CommandLineTools/usr/bin:"
    "/Applications/Xcode.app/Contents/Developer/usr/bin:"
    "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
)
# A legacy --sandbox flag would override this profile. Keep :workspace protections
# on metadata, then narrow reads and remove both shared temporary write roots.
_CONFIG = (
    'default_permissions="dqx"',
    'permissions.dqx.extends=":workspace"',
    (
        'permissions.dqx.filesystem={":root"="deny",":minimal"="read",'
        '":tmpdir"="deny",":slash_tmp"="deny",'
        '"/Library/Developer/CommandLineTools"="read",'
        '"/Applications/Xcode.app/Contents/Developer"="read",'
        '"/opt/homebrew/Cellar"="read","/opt/homebrew/opt"="read",'
        '"/opt/homebrew/bin"="read"}'
    ),
    "permissions.dqx.network.enabled=false",
    'approval_policy="never"',
    'shell_environment_policy.inherit="none"',
    "allow_login_shell=false",
    "project_root_markers=[]",
    "project_doc_max_bytes=0",
    "agents.enabled=false",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    'web_search="disabled"',
    "analytics.enabled=false",
    "feedback.enabled=false",
    "check_for_update_on_startup=false",
    "features.plugins=false",
    "features.remote_plugin=false",
    "features.apps=false",
    "features.browser_use=false",
    "features.computer_use=false",
    "features.image_generation=false",
    "features.view_image=false",
    "features.goals=false",
    "features.memories=false",
    "features.hooks=false",
    "features.shell_snapshot=false",
    "features.workspace_dependencies=false",
    "features.skill_mcp_dependency_install=false",
)
_FAILED = "Codex 没有完成任务。请检查本机 Codex 的版本、登录和网络连接。"
_NO_RESULT = "Codex 没有交回完整的结果，请检查本机 Codex 后重试。"
_SHELL = re.compile(r"""^(?:\S+\s+-[lc]+\s+['"]?)?(?:\S*/)?""")
_TEST = re.compile(
    r"^(?:python[.\d]*(?:\s+-[BIq]+)*\s+-m\s+(?:unittest|pytest)"
    r"|pytest|node\s+--test|(?:npm|pnpm|yarn)\s+(?:run\s+)?test)\b"
)


def _binary() -> str | None:
    # Apps opened from Finder generally have only the system PATH.
    paths = [part for part in os.get_exec_path() if os.path.isabs(part)] + [
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS",
    ]
    return shutil.which("codex", path=os.pathsep.join(paths))


def available() -> bool:
    """Only report whether the local CLI is installed. Do not check credentials."""
    return _binary() is not None


def _launch(directory: Path) -> tuple[Path, list[str], dict[str, str]]:
    cli = _binary()
    if not cli:
        raise RuntimeError("没有找到 Codex，请先在本机安装并登录 Codex。")
    root = directory.resolve(strict=True)
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    if (
        directory.is_symlink()
        or not root.is_dir()
        or not root.name
        or os.path.lexists(root / ".env")
        or not codex.is_absolute()
        or any(p.resolve().is_relative_to(root) for p in (home, codex, Path(cli)))
    ):
        raise RuntimeError("Codex 需要一份独立的工程副本。")

    # The CLI owns its login. Commands inside Codex get a separate environment.
    env = {
        "HOME": str(home),
        "CODEX_HOME": str(codex),
        "PATH": f"{Path(cli).parent}:{_TOOLS}",
        "LANG": "en_US.UTF-8",
    }
    shell = (
        'shell_environment_policy.set={HOME="/var/empty",LANG="en_US.UTF-8",'
        f'PATH="{_TOOLS}",PYTHONDONTWRITEBYTECODE="1",'
        f"TMPDIR={json.dumps(str(root), ensure_ascii=False)},"
        f"TMPPREFIX={json.dumps(str(root / '.dqx-tmp'), ensure_ascii=False)}}}"
    )
    args = [
        cli,
        "--no-daemon",
        "exec",
        "--json",
        "--ephemeral",
        "--strict-config",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--cd",
        str(root),
    ]
    for config in (*_CONFIG, shell):
        args.extend(("-c", config))
    return root, [*args, "-"], env


def _step(event: str, item: dict) -> str:
    if event == "turn.started":
        return "Codex 已接手工程副本。"
    if (
        item.get("type") == "file_change"
        and event == "item.completed"
        and item.get("status") == "completed"
    ):
        return "Codex 已更新副本里的文件。"
    if item.get("type") == "command_execution":
        command = item.get("command")
        program = _SHELL.sub("", command, count=1) if isinstance(command, str) else ""
        test = _TEST.match(program)
        if event == "item.started":
            if test:
                return "Codex 正在运行测试。"
            if (
                re.match(r"^(?:cat|ls|rg|grep|head|tail|find)\b", program)
                and ">" not in program
            ):
                return "Codex 正在查看项目文件。"
            if re.match(r"^(?:apply_patch\b|cat\s*>)", program):
                return "Codex 正在修改副本里的文件。"
            return "Codex 正在副本里运行命令。"
        if event == "item.completed" and test:
            if item.get("exit_code") == 0:
                return "Codex 的测试命令正常退出。"
            if item.get("status") == "failed":
                return "Codex 的测试命令未通过。"
    return ""


async def _result(stream: asyncio.StreamReader, progress: Progress) -> str:
    previous = ""
    summary = ""
    complete = False
    async for line in stream:
        data = json.loads(line)
        if not isinstance(data, dict):
            raise TypeError(_NO_RESULT)
        event, item = data.get("type"), data.get("item", {})
        if not isinstance(item, dict) or not isinstance(event, str):
            raise TypeError(_NO_RESULT)
        if event == "turn.failed" or (event == "error" and complete):
            raise RuntimeError(_FAILED)
        if item.get("type") in ("mcp_tool_call", "web_search", "collab_tool_call"):
            raise RuntimeError("Codex 请求了这次委派范围外的工具，已停止。")
        if event == "turn.completed":
            complete = True
        # A retried stream may recover, but it must deliver a fresh answer.
        if event in ("turn.started", "item.started", "item.completed", "error"):
            complete = False
            summary = ""
        if event == "item.completed" and item.get("type") == "agent_message":
            text = item.get("text")
            if item.get("phase") in (None, "final_answer") and isinstance(text, str):
                summary = text.strip()
        step = _step(event, item)
        if step and step != previous:
            await progress(step)
            previous = step
    if not complete:
        raise RuntimeError(_FAILED)
    if not summary:
        raise RuntimeError(_NO_RESULT)
    return summary


async def _stop(process: asyncio.subprocess.Process) -> None:
    # Let Codex interrupt any command sessions it owns before reaping the group.
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)
        with suppress(TimeoutError):
            async with asyncio.timeout(2):
                await process.communicate()
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.returncode is None:
        await process.communicate()


async def execute(directory: Path, prompt: str, progress: Progress) -> str:
    """Return only the final answer. DQX checks changes and runs acceptance separately."""
    if not prompt.strip():
        raise RuntimeError("请说明这次需要完成的工程任务。")
    try:
        root, args, env = await asyncio.to_thread(_launch, directory)
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=root,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=2 * 1024**2,
        )
        try:
            async with asyncio.timeout(_TIMEOUT):
                assert process.stdin and process.stdout
                process.stdin.write(prompt.encode())
                await process.stdin.drain()
                process.stdin.close()
                result = await _result(process.stdout, progress)
                if await process.wait():
                    raise RuntimeError(_FAILED)
                return agent_summary(result, root, prompt)
        finally:
            await _stop(process)
    except TimeoutError:
        raise RuntimeError("Codex 运行超时，已停止本次委派。") from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise RuntimeError(_FAILED) from None
