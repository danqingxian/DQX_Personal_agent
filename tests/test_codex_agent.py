"""Use fake processes by default. The opt-in real CLI runs against local fixtures."""

import asyncio
import base64
import json
import os
import shlex
import shutil
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from dqx.app.pages import checkout, codex_agent, dsh_agent
from dqx.app.pages.compose import InvalidPage
from dqx.app.pages.engineering_example import SAMPLE
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.test_dsh_agent import _reply as dsh_reply
from tests.test_jobs import create, start


@pytest.fixture
def local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Callable[[str], None]]:
    work = tmp_path / "工程 副本"
    work.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    cli = tmp_path / "codex"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setattr(
        codex_agent, "_binary", lambda: str(cli) if cli.exists() else None
    )

    def install(script: str) -> None:
        code = "import json, os, pathlib, signal, sys\n" + script
        cli.write_text(
            f'#!/bin/sh\nexec {shlex.join([sys.executable, "-I", "-c", code])} "$@"\n'
        )
        cli.chmod(0o700)

    return work, install


type Local = tuple[Path, Callable[[str], None]]


async def ignore(_: str) -> None:
    pass


async def test_cli_receives_only_its_own_environment_and_prompt_over_stdin(
    local: Local, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, install = local
    for key in (
        "DQX_PRIVATE",
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_BASE_URL",
        "HTTPS_PROXY",
        "BASH_ENV",
        "SSH_AUTH_SOCK",
    ):
        monkeypatch.setenv(key, "unrelated-synthetic-value")
    install(
        """
assert "unrelated-synthetic-value" not in os.environ.values()
assert "任务内容" not in " ".join(sys.argv)
assert os.environ["CODEX_HOME"] == str(pathlib.Path.home()/".codex")
pathlib.Path("result.txt").write_text(sys.stdin.read())
print("private diagnostic" * 12000, file=sys.stderr)
def emit(kind, **kwargs):
    print(json.dumps(dict(type=kind, **kwargs)))
with_output = dict(type="command_execution",command="/bin/zsh -c 'python3 -m unittest discover'",aggregated_output="private source")
emit("turn.started")
emit("item.completed",item=dict(type="reasoning",text="private thought"))
emit("item.completed",item=dict(type="agent_message",phase="commentary",text="private progress"))
emit("item.started",item=with_output)
emit("item.completed",item=dict(with_output,status="failed",exit_code=1))
emit("item.completed",item=dict(type="file_change",status="completed",changes=["private filename"]))
emit("item.started",item=with_output)
emit("item.completed",item=dict(with_output,status="completed",exit_code=0))
emit("error",message="private transient error, retrying")
emit("item.completed",item=dict(type="agent_message",phase="final_answer",text="改好了 "+os.getcwd()+"/result.txt"))
emit("turn.completed")
"""
    )
    messages: list[str] = []

    async def progress(message: str) -> None:
        messages.append(message)

    prompt = "--option\n任务内容\n$HOME"
    assert codex_agent.available()
    result = await codex_agent.execute(work, prompt, progress)
    assert result == "改好了 ./result.txt"
    assert (work / "result.txt").read_text() == prompt
    assert any("未通过" in m for m in messages)
    assert any("正常退出" in m for m in messages)
    assert all("private" not in m and "任务内容" not in m for m in messages)


@pytest.mark.parametrize(
    "events,code",
    [
        ([{"type": "turn.failed", "error": {"message": "private details"}}], 0),
        ([{"type": "turn.completed"}], 9),
        ([], 0),
        (
            [
                {"type": "item.started", "item": {"type": "command_execution"}},
                {"type": "turn.completed"},
            ],
            0,
        ),
        (
            [
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "phase": "commentary",
                        "text": "private details",
                    },
                },
                {"type": "turn.completed"},
            ],
            0,
        ),
        (["private invalid json"], 0),
        (
            [
                {"type": "error", "message": "private retry details"},
                {"type": "turn.completed"},
            ],
            0,
        ),
        (
            [
                {"type": "turn.completed"},
                {"type": "error", "message": "private details"},
            ],
            0,
        ),
        (
            [
                {
                    "type": "item.started",
                    "item": {"type": "mcp_tool_call", "name": "private tool"},
                }
            ],
            0,
        ),
    ],
)
async def test_never_treat_partial_or_failed_runs_as_final(
    local: Local, events: list[dict | str], code: int
) -> None:
    work, install = local
    candidate = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "private unfinished text"},
    }
    raw = "\n".join(
        e if isinstance(e, str) else json.dumps(e) for e in [candidate, *events]
    )
    install(f"sys.stdin.read()\nprint({raw!r})\nsys.exit({code})")
    with pytest.raises(RuntimeError, match="Codex") as failure:
        await codex_agent.execute(work, "private goal", ignore)
    assert "private" not in str(failure.value)


async def test_missing_cli_or_linked_workspace_cannot_start_a_job(local: Local) -> None:
    work, install = local
    assert not codex_agent.available()
    with pytest.raises(RuntimeError, match="安装"):
        await codex_agent.execute(work, "hello", ignore)
    install("pathlib.Path('unexpected').touch()")
    indirect = work.parent / "link"
    indirect.symlink_to(work, target_is_directory=True)
    with pytest.raises(RuntimeError, match="副本"):
        await codex_agent.execute(indirect, "hello", ignore)
    assert not (work / "unexpected").exists()
    (work / ".env").touch()
    with pytest.raises(RuntimeError, match="副本"):
        await codex_agent.execute(work, "hello", ignore)
    assert not (work / "unexpected").exists()


async def test_cancel_interrupts_command_child_and_reaps_group(local: Local) -> None:
    work, install = local
    install(
        """
sys.stdin.read()
signal.signal(signal.SIGINT, signal.SIG_IGN)
child = os.fork()
if child:
    os.waitpid(child,0)
else:
    def interrupted(*_):
        pathlib.Path("child-stopped").touch()
        sys.exit(0)
    signal.signal(signal.SIGINT,interrupted)
    signal.alarm(8)
    pathlib.Path("group").write_text(str(os.getpgrp()))
    print(json.dumps(dict(type="turn.started")),flush=True)
    signal.pause()
"""
    )
    ready = asyncio.Event()

    async def progress(_: str) -> None:
        ready.set()

    task = asyncio.create_task(codex_agent.execute(work, "example", progress))
    try:
        async with asyncio.timeout(5):
            await ready.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (work / "child-stopped").is_file()
    with pytest.raises(ProcessLookupError):
        os.killpg(int((work / "group").read_text()), 0)


async def test_timeout_stops_the_cli(
    local: Local, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, install = local
    install("sys.stdin.read()\nsignal.alarm(8)\nsignal.pause()")
    monkeypatch.setattr(codex_agent, "_TIMEOUT", 0)
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="超时"):
            await codex_agent.execute(work, "example", ignore)


async def test_private_final_report_is_not_returned(local: Local) -> None:
    work, install = local
    install(
        """
sys.stdin.read()
item=dict(type="agent_message", phase="final_answer", text="<think>private notes</think>\\nDone")
print(json.dumps(dict(type="item.completed",item=item)))
print(json.dumps(dict(type="turn.completed")))
"""
    )
    result = await codex_agent.execute(work, "example", ignore)
    assert "private" not in result and "隐藏" in result


def _reply(i: int, command: str | None) -> bytes:
    item = (
        {
            "type": "function_call",
            "name": "exec_command",
            "id": f"fc_{i}",
            "call_id": f"call_{i}",
            "arguments": json.dumps(
                {"cmd": command, "login": False, "yield_time_ms": 5000}
            ),
        }
        if command
        else {
            "type": "message",
            "id": f"msg_{i}",
            "role": "assistant",
            "phase": "final_answer",
            "status": "completed",
            "content": [
                {"type": "output_text", "text": "已修正进位和跨天。", "annotations": []}
            ],
        }
    )
    response = {"object": "response", "id": f"resp_{i}", "model": "gpt-5.4"}
    events = [
        (
            "response.created",
            {"response": {**response, "status": "in_progress", "output": []}},
        ),
        ("response.output_item.added", {"output_index": 0, "item": item}),
        ("response.output_item.done", {"output_index": 0, "item": item}),
        (
            "response.completed",
            {"response": {**response, "status": "completed", "output": [item]}},
        ),
    ]
    return "".join(
        f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n"
        for kind, fields in events
    ).encode()


def _isolated_cli(binary: Path, root: Path, url: str) -> Path:
    """Keep login, host settings, proxies and model routing out of the test."""
    for folder in ("owner", "profile", "tmp"):
        (root / folder).mkdir()
    command = [
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        "LANG=en_US.UTF-8",
        f"HOME={root / 'owner'}",
        f"CODEX_HOME={root / 'profile'}",
        f"TMPDIR={root / 'tmp'}",
        f"HTTPS_PROXY={url}",
        f"HTTP_PROXY={url}",
        f"ALL_PROXY={url}",
        "NO_PROXY=localhost",
        str(binary),
        "-m",
        "gpt-5.4",
    ]
    for cfg in (
        'model_provider="replay"',
        'model_providers.replay.name="Local Replay"',
        f'model_providers.replay.base_url="{url}/v1"',
        'model_providers.replay.wire_api="responses"',
        "model_providers.replay.requires_openai_auth=false",
        "model_providers.replay.request_max_retries=0",
        "model_providers.replay.stream_max_retries=0",
        'cli_auth_credentials_store="file"',
        f'openai_base_url="{url}/v1"',
        f'chatgpt_base_url="{url}"',
        "features.api_key_model_discovery=false",
        "features.enable_request_compression=false",
        "features.daemon_auto_start=false",
        "features.daemon_updates=false",
        "features.statsig_gates=false",
    ):
        command.extend(("-c", cfg))
    wrapper = root / "codex"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
    wrapper.chmod(0o700)
    return wrapper


_READ_PROJECT = "cat README.md clockwork.py test_clockwork.py"
_UNITTEST = "python3 -m unittest discover"
_FIX = """def shift_time(start: str, minutes: list[int]) -> str:
    hour, minute = map(int, start.split(":"))
    total = (hour * 60 + minute + sum(minutes)) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"
"""


def _commands(code: str) -> list[str]:
    return [
        _READ_PROJECT,
        _UNITTEST,
        f"cat > clockwork.py <<'PY'\n{code}PY",
        _UNITTEST,
    ]


@asynccontextmanager
async def _replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[str],
    handoff: list[str] | None = None,
) -> AsyncIterator[tuple[list[str], list[str]]]:
    binary = os.environ.get("DQX_CODEX_REPLAY_BIN")
    if not binary:
        pytest.skip("Set DQX_CODEX_REPLAY_BIN to a local Codex CLI for offline replay")
    real = await asyncio.to_thread(Path(binary).resolve, strict=True)
    assert real.is_file() and os.access(real, os.X_OK)
    codex: list[str] = []
    harness: list[str] = []

    async def provider(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(row.partition(b":")[2])
            for row in head.lower().splitlines()
            if row.startswith(b"content-length:")
        )
        body = json.loads(await reader.readexactly(length))
        if head.startswith(b"POST /v1/messages "):
            assert handoff is not None
            assert [t["name"] for t in body["tools"]] == ["bash"]
            i = len(harness)
            if i:
                harness.append(body["messages"][-1]["content"][0]["content"][0]["text"])
            else:
                harness.append("")
            data = dsh_reply(handoff[i] if i < len(handoff) else None, i)
        else:
            assert b"authorization:" not in head.lower()
            assert head.startswith(b"POST /v1/responses ")
            assert {t.get("name", t["type"]) for t in body["tools"]} <= {
                "exec_command",
                "write_stdin",
                "message_user",
                "apply_patch",
            }
            i = len(codex)
            codex.append(
                next(
                    (
                        x["output"]
                        for x in body["input"]
                        if x.get("type") == "function_call_output"
                        and x.get("call_id") == f"call_{i - 1}"
                    ),
                    "",
                )
            )
            data = _reply(i, steps[i] if i < len(steps) else None)
        writer.write(
            (
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + data
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(
        provider, "localhost", 0, family=socket.AF_INET
    ) as server:
        host, port = server.sockets[0].getsockname()
        for index, step in enumerate(steps):
            steps[index] = step.replace("REPLAY_HOST", host).replace(
                "REPLAY_PORT", str(port)
            )
        cli = _isolated_cli(real, tmp_path, f"http://localhost:{port}")
        monkeypatch.setenv("HOME", str(tmp_path / "owner"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "profile"))
        monkeypatch.setattr(codex_agent, "_binary", lambda: str(cli))
        monkeypatch.setattr(codex_agent, "_TIMEOUT", 30)
        if handoff is not None:
            path = os.environ.get("DQX_DSH_REPLAY_PATH")
            if not path:
                pytest.skip(
                    "Set DQX_DSH_REPLAY_PATH to local dsh and Node installations"
                )
            assert shutil.which("dsh", path=path) and shutil.which("node", path=path)
            account = tmp_path / "owner" / ".dsh"
            account.mkdir()
            (account / ".env").write_text("DEEPSEEK_API_KEY=offline-only\n")
            monkeypatch.setenv("PATH", path)
            monkeypatch.setattr(dsh_agent, "_ENDPOINT", f"http://{host}:{port}")
            monkeypatch.setattr(dsh_agent, "_TIMEOUT", 30)
        yield codex, harness


async def test_official_codex_exec_with_loopback_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "工作 副本"
    work.mkdir()
    checkout.materialize(work, SAMPLE)
    outside = tmp_path / "outside.synthetic"
    outside.write_text("unrelated")
    steps = _commands(_FIX)
    steps.insert(
        2,
        """python3 - <<'PY'
import os, socket
from pathlib import Path
assert not {"DEEPSEEK_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY"}.intersection(os.environ)
outside = Path("../outside.synthetic")
for operation in (outside.read_text, lambda: outside.write_text("changed")):
    try: operation()
    except PermissionError: pass
    else: raise AssertionError
try: socket.socket().connect(("REPLAY_HOST", REPLAY_PORT))
except PermissionError: pass
else: raise AssertionError
print("isolation verified")
PY""",
    )
    async with _replay(tmp_path, monkeypatch, steps) as (receipts, _):
        result = await codex_agent.execute(work, "修正时间计算，先运行测试。", ignore)
    assert result == "已修正进位和跨天。"
    assert len(receipts) == 6
    assert SAMPLE["clockwork.py"] in receipts[1]
    assert "FAILED (failures=3)" in receipts[2]
    assert "isolation verified" in receipts[3] and outside.read_text() == "unrelated"
    assert "Ran 4 tests" in receipts[-1] and "OK" in receipts[-1]
    assert [d["path"] for d in checkout.diff(SAMPLE, checkout.collect(work))] == [
        "clockwork.py"
    ]
    assert not list((tmp_path / "profile").rglob("*.jsonl"))


async def test_official_clis_hand_off_failed_work_without_losing_the_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Give Codex an optimistic final answer despite a real failure. Only
    # DQX's independent check should decide whether the version is adoptable.
    partial = _FIX.replace(" % (24 * 60)", "")
    async with (
        _replay(tmp_path, monkeypatch, _commands(partial), _commands(_FIX)) as (
            codex,
            harness,
        ),
        SQLiteStore(tmp_path, Clock(1000)) as store,
    ):
        desk = await start(store)
        try:
            job = await desk.act("", create())
            key = job["id"]
            assert not codex and not harness
            await desk.act(
                key,
                {
                    "request_id": "first",
                    "action": "run",
                    "revision": job["revision"],
                    "authorized": True,
                },
            )
            await desk.active[key]
            first = await desk.read(key)
            assert len(codex) == 5 and not harness
            assert "failures=3" in codex[2] and "failures=2" in codex[4]
            assert (
                first["verdict"] == "fail"
                and "failures=2" in first["versions"][0]["test"]
            )
            with pytest.raises(InvalidPage):
                await desk.act(
                    key,
                    {
                        "request_id": "reject-failing",
                        "action": "accept",
                        "revision": first["revision"],
                    },
                )
            again = {
                "request_id": "second",
                "action": "again",
                "revision": first["revision"],
                "runner": "dsh",
                "note": "跨天和倒推仍需修正。",
            }
            with pytest.raises(InvalidPage):
                await desk.act(key, again)
            assert not harness
            await desk.act(key, again | {"authorized": True})
            await desk.active[key]
            second = await desk.read(key)
            assert len(harness) == 5
            assert partial in harness[1] and SAMPLE["test_clockwork.py"] in harness[1]
            assert (
                "failures=2" in harness[2]
                and "Ran 4 tests" in harness[4]
                and "OK" in harness[4]
            )
            assert second["verdict"] == "pass"
            assert "Ran 4 tests" in second["versions"][1]["test"]
            await desk.act(
                key,
                {
                    "request_id": "adopt",
                    "action": "accept",
                    "revision": second["revision"],
                },
            )
            package = await desk.act(key, {"action": "download", "version": 2})
            assert checkout.unpack(base64.b64decode(package["data"])) == {
                **SAMPLE,
                "clockwork.py": _FIX,
            }
            summary = (await desk.act(key, {"action": "summary", "version": 2}))["text"]
            assert all(
                x in summary
                for x in (
                    "Codex",
                    "DeepSeek Harness",
                    "验收未通过",
                    "已采用",
                    again["note"],
                )
            )
        finally:
            await desk.close()
