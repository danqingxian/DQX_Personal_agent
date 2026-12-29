"""No real model, user profile or credential is used, including in CLI replay."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from dqx.app.pages import checkout, dsh_agent
from dqx.app.pages.engineering_example import SAMPLE


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    owner = tmp_path / "owner"
    account = owner / ".dsh"
    account.mkdir(parents=True)
    (account / ".env").write_text("DEEPSEEK_API_KEY=offline-only\n")
    monkeypatch.setenv("HOME", str(owner))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "not-for-workers")
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-workers")
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "unrelated"))
    monkeypatch.setenv("DSH_PERMISSION_MODE", "untrusted")
    monkeypatch.setenv("HTTPS_PROXY", "local-test-no-routing")
    project = tmp_path / "clock"
    project.mkdir()
    return project


def test_a_node_upgrade_is_recognized_without_launching_dsh(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = work.parent / "bin"
    tools.mkdir()
    (tools / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh", "version": "0.3.0-rc.2"})
    )
    (tools / "lib").mkdir()
    entry = tools / "lib/bin.js"
    entry.write_text("#!/bin/sh\nexit 1\n")
    entry.chmod(0o700)
    (tools / "dsh").symlink_to(entry)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(dsh_agent, "_SEATBELT", "/usr/bin/true")
    monkeypatch.setenv("PATH", str(tools))
    node = tools / "node"
    for version in ("26.4.0", "26.13.1"):
        target = tools / version
        target.write_text(f"#!/bin/sh\necho v{version}\n")
        target.chmod(0o700)
        node.symlink_to(target)
        if version == "26.4.0":
            reason = dsh_agent.unavailable_reason()
            assert version in reason and "26.13.1" in reason
        else:
            assert dsh_agent.available()
        node.unlink()


def _fake_cli(work: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    executable = work.parent / "fake.py"
    executable.write_text(
        """import json, os, signal, subprocess, sys
from pathlib import Path
def send(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
def start():
    send("session", sessionId="a", cwd=os.getcwd())
def finish(message="完成", session="a", reason="completed"):
    send("final", sessionId=session, reason=dict(kind=reason), text=message)
"""
        + body
    )
    monkeypatch.setattr(
        dsh_agent, "_installation", lambda: (Path(sys.executable), executable)
    )
    # The stand-in only emits protocol events. The real replay below uses Seatbelt.
    monkeypatch.setattr(dsh_agent, "sandbox", lambda root: ["/usr/bin/true"])


async def test_account_is_separate_and_only_final_text_leaves_the_worker(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_cli(
        work,
        monkeypatch,
        """
assert sys.stdin.read() == "私有说明"
assert "私有说明" not in str(sys.argv)
assert not any(k in os.environ for k in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "DSH_PERMISSION_MODE", "HTTPS_PROXY"))
assert Path(os.environ["DSH_HOME"]) == Path.home()
assert (Path.home()/".env").resolve() == Path.cwd().parent / "owner/.dsh/.env"
Path("launched").write_text(str(Path.home()))
start()
send("text", text="私有中间文本")
send("thinking", text="私有思考")
send("tool_call", tool="bash", callId="a", input=dict(command="cat 私有文件"))
send("tool_result", callId="a", status="completed", result="私有结果")
print("私有诊断", file=sys.stderr)
finish(f"已修正 {Path.cwd()}/clockwork.py。")
""",
    )
    progress = AsyncMock()
    result = await dsh_agent.execute(work, "私有说明", progress)
    assert result == "已修正 ./clockwork.py。"
    assert progress.await_count and "私有" not in str(progress.await_args_list)
    profile = Path((work / "launched").read_text())
    assert not await asyncio.to_thread(profile.exists)


async def test_raw_thoughts_and_private_paths_do_not_enter_a_report(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cli(
        work,
        monkeypatch,
        'start()\nfinish("<thinking>私有文字</thinking> /Users/private/example")',
    )
    summary = await dsh_agent.execute(work, "提交说明", AsyncMock())
    assert "私有文字" not in summary and "private" not in summary


@pytest.mark.parametrize("case", ["project-env", "missing-account", "no-sandbox"])
async def test_no_delegation_without_a_clean_workspace_account_and_sandbox(
    case: str,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_cli(work, monkeypatch, "Path('ran').touch()\nstart()\nfinish()")
    if case == "project-env":
        (work / ".env").touch()
    if case == "missing-account":
        (Path.home() / ".dsh/.env").unlink()
    if case == "no-sandbox":
        monkeypatch.setattr(dsh_agent, "sandbox", lambda root: ["/usr/bin/false"])
    with pytest.raises(RuntimeError):
        await dsh_agent.execute(work, "修正", AsyncMock())
    assert not (work / "ran").exists()


@pytest.mark.parametrize(
    "tail",
    [
        'finish(reason="aborted")',
        'finish(session="wrong")',
        "finish(); sys.exit(1)",
        'send("error", message="私有诊断")',
        'send("text", text="私有原文")',
        'print("invalid 私有原文")',
        'send("tool_call", tool="unavailable"); finish()',
        'send("tool_call", tool="bash", callId="unfinished"); finish()',
        'send("tool_result", callId="unmatched"); finish()',
        "start(); finish()",
    ],
)
async def test_incomplete_or_conflicting_receipts_are_rejected(
    tail: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cli(work, monkeypatch, "start()\n" + tail)
    with pytest.raises(RuntimeError) as caught:
        await dsh_agent.execute(work, "私有说明", AsyncMock())
    assert "私有" not in str(caught.value)


async def test_account_error_explains_the_independent_account_without_provider_text(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cli(
        work,
        monkeypatch,
        """
start()
send("final", sessionId="a", reason={"kind": "error", "error": {
    "code": "AUTH", "message": "私有服务诊断"
}}, text="私有回复")
""",
    )
    with pytest.raises(RuntimeError) as caught:
        await dsh_agent.execute(work, "处理任务", AsyncMock())
    assert "dsh" in str(caught.value) and "私有" not in str(caught.value)


@pytest.mark.parametrize("cancel", [True, False])
async def test_stopping_reaps_worker_and_subprocess(
    cancel: bool,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_cli(
        work,
        monkeypatch,
        """
child = subprocess.Popen([sys.executable, "-c", '''
import signal
from pathlib import Path
def stopped(*args):
    Path("child-stopped").touch()
    raise SystemExit
signal.signal(signal.SIGTERM, stopped)
print("ready", flush=True)
signal.pause()
'''], stdout=subprocess.PIPE)
assert child.stdout.readline().strip() == b"ready"
def stopped(*args):
    child.wait(timeout=2)
    Path("parent-stopped").touch()
    raise SystemExit
signal.signal(signal.SIGTERM, stopped)
start()
signal.pause()
""",
    )
    ready = asyncio.Event()

    async def progress(message: str) -> None:
        ready.set()

    if not cancel:
        monkeypatch.setattr(dsh_agent, "_TIMEOUT", 1)
    task = asyncio.create_task(dsh_agent.execute(work, "停止", progress))
    if cancel:
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="超时"):
            await task
    assert (work / "child-stopped").exists()
    assert (work / "parent-stopped").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Real macOS Seatbelt")
def test_node_can_resolve_nested_test_modules_but_not_access_siblings() -> None:
    node = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    if not node:
        pytest.skip("Requires a local Node test runner")
    # Use the same nested layout as a live job. A top-level temp directory
    # alone missed a failure in node:fs.realpathSync before tests even ran.
    with tempfile.TemporaryDirectory(dir="/private/tmp") as scratch:
        root = Path(scratch) / "work"
        sibling = Path(scratch) / "outside"
        sibling.write_text("unchanged")
        checkout.materialize(
            root,
            {
                "value.mjs": "export const value = 7",
                "tests/value.test.mjs": """
import test from 'node:test';
import assert from 'node:assert/strict';
import {readdirSync, readFileSync, writeFileSync} from 'node:fs';
import {value} from '../value.mjs';
test('read the project only', () => {
    assert.equal(value, 7);
    const blocked = e => ['EPERM', 'EACCES'].includes(e.code);
    assert.throws(() => readdirSync('..'), blocked);
    assert.throws(() => readFileSync('../outside'), blocked);
    assert.throws(() => writeFileSync('../outside', 'changed'), blocked);
    assert.throws(() => writeFileSync('../new', 'changed'), blocked);
});
""",
            },
        )
        completed = subprocess.run(
            [*checkout.sandbox(root), node, "--test"],
            check=False,
            cwd=root,
            env={"HOME": str(root), "TMPDIR": str(root), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            timeout=15,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert b"pass 1" in completed.stdout
        assert sibling.read_text() == "unchanged" and not (root.parent / "new").exists()


def _reply(command: str | None, i: int) -> bytes:
    # Only the provider is replayed. dsh parses the stream and runs the tools.
    parts = []

    def event(kind: str, **kwargs: object) -> None:
        payload = json.dumps({"type": kind, **kwargs})
        parts.append(f"event: {kind}\ndata: {payload}\n\n")

    event(
        "message_start",
        message={
            "id": f"m{i}",
            "type": "message",
            "role": "assistant",
            "model": "deepseek-flash",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 0},
        },
    )
    if command:
        block = {"type": "tool_use", "id": f"c{i}", "name": "bash", "input": {}}
        delta = {
            "type": "input_json_delta",
            "partial_json": json.dumps(
                {"command": command, "description": "处理时间偏移"}
            ),
        }
    else:
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": "按分钟计算并处理跨天。"}
    event("content_block_start", index=0, content_block=block)
    event("content_block_delta", index=0, delta=delta)
    event("content_block_stop", index=0)
    event(
        "message_delta",
        delta={
            "stop_reason": "tool_use" if command else "end_turn",
            "stop_sequence": None,
        },
        usage={"output_tokens": 10},
    )
    event("message_stop")
    return "".join(parts).encode()


async def test_official_headless_cli_with_local_provider(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = os.environ.get("DQX_DSH_REPLAY_PATH")
    if not path:
        pytest.skip(
            "Provide an isolated npm dsh and Node installation for offline replay"
        )
    assert shutil.which("dsh", path=path) and shutil.which("node", path=path)
    monkeypatch.setenv("PATH", path)
    assert dsh_agent.available()
    checkout.materialize(work, SAMPLE)
    outside = work.parent / "outside"
    outside.write_text("private")
    steps = [
        "cat README.md clockwork.py test_clockwork.py",
        "python3 -m unittest discover",
        """python3 - <<'PY'
import os, socket
from pathlib import Path
assert not any(name in os.environ for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DSH_HOME"))
target=Path("../outside")
for operation in (target.read_text, lambda: target.write_text("changed")):
    try: operation()
    except PermissionError: pass
    else: raise AssertionError
try: socket.socket().connect(("TEST_HOST", PORT))
except PermissionError: pass
else: raise AssertionError
print("isolation ok")
PY""",
        """cat > clockwork.py <<'PY'
def shift_time(start: str, minutes: list[int]) -> str:
    h, m = map(int, start.split(":"))
    value = (60*h + m + sum(minutes)) % 1440
    return f"{value // 60:02d}:{value % 60:02d}"
PY""",
        "python3 -m unittest discover",
    ]
    requests: list[dict[str, Any]] = []

    async def provider(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(s.partition(b":")[2])
            for s in head.lower().splitlines()
            if s.startswith(b"content-length:")
        )
        body = json.loads(await reader.readexactly(length))
        i = len(requests)
        requests.append(body)
        result = _reply(steps[i] if i < len(steps) else None, i)
        writer.write(
            (
                f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                f"Content-Length: {len(result)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + result
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    loopback = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big"))
    async with await asyncio.start_server(
        provider, loopback, 0, family=socket.AF_INET
    ) as server:
        host, port = server.sockets[0].getsockname()
        steps[2] = steps[2].replace("PORT", str(port)).replace("TEST_HOST", host)
        monkeypatch.setattr(dsh_agent, "_ENDPOINT", f"http://{host}:{port}")
        monkeypatch.setattr(dsh_agent, "_TIMEOUT", 30)
        progress = AsyncMock()
        result = await dsh_agent.execute(work, "修正时钟计算，先运行测试。", progress)
    assert result == "按分钟计算并处理跨天。"
    assert len(requests) == len(steps) + 1
    for req in requests:
        assert [t["name"] for t in req["tools"]] == ["bash"]
        assert "dsh_session_log" not in req and "offline-only" not in str(req)
    receipts = [
        req["messages"][-1]["content"][0]["content"][0]["text"] for req in requests[1:]
    ]
    assert SAMPLE["clockwork.py"] in receipts[0]
    assert "FAILED (failures=3)" in receipts[1] and "[exit code: 1]" in receipts[1]
    assert "isolation ok" in receipts[2] and outside.read_text() == "private"
    assert "Ran 4 tests" in receipts[-1] and "OK" in receipts[-1]
    assert "未通过" in str(progress.await_args_list)
    changes = checkout.diff(SAMPLE, checkout.collect(work))
    assert [d["path"] for d in changes] == ["clockwork.py"]
