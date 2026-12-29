"""The Mac's Codex steps against the fake codex-acp in `tests/fake_acp.py`: sessions and
pins, DQX tool calls held open across steps, a killed adapter, steering, refusals and the
per-bot tool list."""

import asyncio
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from computer.mac.codex import PINS, TOOL_TIMEOUT, Codex, Interrupted, Setup
from computer.mac.log import Log
from computer.mac.program import Home, Program
from dqx.link.server import Relay
from tests.test_link import FAST, running, until
from tests.test_mac_program import DQX, relay

__all__ = ["relay"]

FAKE = Path(__file__).with_name("fake_acp.py")
NOTE = {
    "name": "note",
    "description": "Write a note.",
    "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
}
RECALL = {
    "name": "recall",
    "description": "Recall.",
    "input_schema": {"type": "object", "properties": {}},
}
RULES = [
    {"match": "做完了", "do": [{"reply": "收到结果：{prompt}"}]},
    {
        "match": "调工具",
        "do": [
            {"say": "我去调。"},
            {"call": "note", "arguments": {"text": "hi"}},
            {"reply": "结果是 {result}；插话 {steer}"},
        ],
    },
    {
        "match": "调别的",
        "do": [{"call": "recall", "arguments": {}}, {"reply": "{result}"}],
    },
    {"match": "越权", "do": [{"exec": "touch /etc/x"}, {"reply": "不该到这"}]},
    {"match": "等插话", "do": [{"until": "steer"}, {"reply": "插话是 {steer}"}]},
    {"match": "", "do": [{"reply": "你说 {prompt}；之前 {earlier}"}]},
]


class Mac:
    """A short folder (unix socket paths are capped at 104 bytes), the fake's state and
    script, and the Codex steps under test."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.state = folder / "acp"
        self.setup = Setup(
            (sys.executable, str(FAKE)), folder / "codex.sock", folder / "DQX"
        )

    def script(
        self,
        pins: dict[str, str] | None = None,
        resume_pins: dict[str, str] | None = None,
    ) -> None:
        path = self.folder / "script.json"
        script = {"pins": pins or {}, "resume_pins": resume_pins or {}, "rules": RULES}
        path.write_text(json.dumps(script))
        os.environ["FAKE_ACP_SCRIPT"] = str(path)
        os.environ["FAKE_ACP_STATE"] = str(self.state)

    def journal(self, kind: str | None = None) -> list[dict[str, Any]]:
        path = self.state / "journal.jsonl"
        if not path.exists():
            return []
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        return [line for line in lines if kind is None or line["kind"] == kind]

    async def kill(self, codex: Codex) -> None:
        """SIGKILL the bot's adapter and everything it started, and wait until the
        program has seen it end."""
        os.killpg(self.journal("start")[-1]["pgid"], signal.SIGKILL)
        await codex._adapters["iris"].ended.wait()


@pytest.fixture
def folder() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="bc", dir="/tmp"))
    yield path
    shutil.rmtree(path)


@pytest.fixture
async def mac(folder: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Mac]:
    monkeypatch.setenv("FAKE_ACP_STATE", "")
    monkeypatch.setenv("FAKE_ACP_SCRIPT", "")
    mac = Mac(folder)
    mac.script()
    yield mac


@pytest.fixture
async def codex(mac: Mac) -> AsyncIterator[Codex]:
    log = Log(mac.folder / "log.sqlite", time.time)
    await log.open()
    codex = Codex(mac.setup, log)
    yield codex
    await codex.close()
    await log.close()


def step(
    *messages: str,
    results: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    turn: str = "t1",
    key: str = "iris:s:main",
) -> dict[str, Any]:
    return {
        "key": key,
        "turn": turn,
        "bot": "iris",
        "persona": "你是 iris。",
        "messages": list(messages),
        "results": results or [],
        "tools": [NOTE] if tools is None else tools,
    }


def result(id: str, content: str = "记下了", name: str = "note") -> dict[str, Any]:
    return {"id": id, "name": name, "content": content, "is_error": False}


async def test_a_first_step_opens_a_pinned_session_and_answers(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        first = await codex.step(step("你好"))
        second = await codex.step(step("还记得吗"))
    assert first == {"kind": "final", "text": "你说 你好；之前 "}
    assert second == {"kind": "final", "text": "你说 还记得吗；之前 你好"}
    [new] = mac.journal("new")
    assert new["config"] == PINS
    assert new["cwd"] == str(mac.folder / "DQX" / "iris")
    assert stat.S_IMODE((mac.folder / "DQX" / "iris").stat().st_mode) == 0o700
    [listed] = mac.journal("mcp_list")
    assert listed["tools"] == ["note"]
    assert listed["timeout"] == TOOL_TIMEOUT
    assert listed["args"][-2] == "iris"
    assert len(mac.journal("start")) == 1


async def test_a_dqx_call_stays_open_until_a_later_step_brings_its_result(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        asked = await codex.step(step("调工具"))
        [call] = mac.journal("mcp_call")
        assert asked == {
            "kind": "tool",
            "id": call["call"],
            "name": "note",
            "arguments": {"text": "hi"},
            "text": "我去调。",
        }
        answered = await codex.step(step(results=[result(call["call"])]))
    assert answered == {"kind": "final", "text": "结果是 记下了；插话 "}
    [permission] = mac.journal("permission")
    assert permission["picked"] == "approved"


async def test_a_steer_reaches_the_running_prompt_before_the_result(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("调工具"))
        [call] = mac.journal("mcp_call")
        answered = await codex.step(step("顺便用英文", results=[result(call["call"])]))
    assert answered == {"kind": "final", "text": "结果是 记下了；插话 顺便用英文"}
    kinds = [line["kind"] for line in mac.journal()]
    assert kinds.index("steer") < kinds.index("mcp_result")
    assert len(mac.journal("prompt")) == 1


async def test_a_killed_adapter_resumes_and_the_result_goes_in_as_a_message(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("调工具"))
        [call] = mac.journal("mcp_call")
        await mac.kill(codex)
        answered = await codex.step(step(results=[result(call["call"])]))
    assert answered["kind"] == "final"
    assert "note" in answered["text"] and "记下了" in answered["text"]
    assert "不要再调一次" in answered["text"]
    assert len(mac.journal("start")) == 2
    [resume] = mac.journal("resume")
    assert (resume["config"], resume["persona"]) == (PINS, "你是 iris。")
    # The call is not made a second time.
    assert len(mac.journal("mcp_call")) == 1


async def test_a_kill_while_codex_works_interrupts_the_step(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        waiting = asyncio.create_task(codex.step(step("等插话")))
        await until(lambda: bool(mac.journal("prompt")))
        os.killpg(mac.journal("start")[-1]["pgid"], signal.SIGKILL)
        with pytest.raises(Interrupted):
            await waiting


async def test_an_unpinned_session_is_never_prompted(mac: Mac, codex: Codex) -> None:
    mac.script(pins={"mode": "full"})
    async with asyncio.timeout(20):
        outcome = await codex.step(step("你好"))
    assert outcome["kind"] == "error"
    assert "mode 是 full，要 workspace-write" in outcome["message"]
    assert mac.journal("prompt") == []
    # Not kept, so the next step tries a new session instead of resuming this one.
    assert await codex._log.session("iris:s:main") is None


async def test_a_resumed_session_that_comes_back_unpinned_is_never_prompted(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("你好"))
        mac.script(resume_pins={"reasoning_effort": "xhigh"})
        await mac.kill(codex)
        outcome = await codex.step(step("还在吗"))
    assert outcome["kind"] == "error"
    assert "reasoning_effort 是 xhigh，要 low" in outcome["message"]
    assert len(mac.journal("resume")) == 1
    assert [p["text"] for p in mac.journal("prompt")] == ["你好"]


async def test_codex_going_beyond_its_mode_is_refused_and_ends_the_step(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        outcome = await codex.step(step("越权"))
        await until(lambda: bool(mac.journal("stop")))
        after = await codex.step(step("你好", turn="t2"))
    assert outcome == {
        "kind": "error",
        "message": "Codex 想在 Mac 上做超出权限的事，已拒绝：touch /etc/x",
    }
    [permission] = mac.journal("permission")
    assert permission["picked"] == "abort"
    assert mac.journal("cancel")
    # The cancelled prompt's end is not taken for the next step's answer.
    assert after["kind"] == "final" and after["text"].startswith("你说 你好")


async def test_a_call_outside_the_steps_tools_never_reaches_dqx(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        outcome = await codex.step(step("调别的", tools=[NOTE]))
    assert outcome == {"kind": "final", "text": "这个 bot 没有 recall 这个工具。"}


async def test_other_tools_replace_an_idle_adapter_but_not_one_holding_a_call(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("调工具"))
        [call] = mac.journal("mcp_call")
        # A call is open: the adapter stays, and the step's own set decides.
        held = await codex.step(step(results=[result(call["call"])], tools=[RECALL]))
        assert held["kind"] == "final"
        assert len(mac.journal("start")) == 1
        await codex.step(step("你好", tools=[NOTE, RECALL]))
    assert len(mac.journal("start")) == 2
    assert [line["tools"] for line in mac.journal("mcp_list")] == [
        ["note"],
        ["note", "recall"],
    ]
    assert len(mac.journal("resume")) == 1


async def test_a_new_turn_cancels_a_prompt_left_from_an_earlier_one(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("调工具"))
        # DQX's turn ended without the result; the next turn starts afresh.
        answered = await codex.step(step("你好", turn="t2"))
    assert answered["kind"] == "final" and answered["text"].startswith("你说 你好")
    assert mac.journal("cancel")
    assert mac.journal("mcp_result") == []


async def test_a_cancelled_step_cancels_codex(mac: Mac, codex: Codex) -> None:
    async with asyncio.timeout(20):
        waiting = asyncio.create_task(codex.step(step("等插话")))
        await until(lambda: bool(mac.journal("prompt")))
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await until(lambda: bool(mac.journal("stop")))
    assert mac.journal("stop")[0]["reason"] == "cancelled"


async def test_the_server_refuses_calls_without_an_id_or_from_another_session(
    mac: Mac, codex: Codex
) -> None:
    async with asyncio.timeout(20):
        await codex.step(step("你好"))
        adapter = codex._adapters["iris"]
        reader, writer = await asyncio.open_unix_connection(str(mac.setup.socket))
        writer.write(
            json.dumps({"bot": "iris", "token": adapter.token}).encode() + b"\n"
        )
        [session] = adapter.by_id
        answers = []
        for n, meta in enumerate(
            [{"sessionId": session}, {"sessionId": "other", "callId": "c1"}]
        ):
            call = {"name": "note", "arguments": {}, "_meta": meta}
            request = {
                "jsonrpc": "2.0",
                "id": n,
                "method": "tools/call",
                "params": call,
            }
            writer.write(json.dumps(request).encode() + b"\n")
            answers.append(json.loads(await reader.readline())["result"])
        writer.close()
    assert [a["isError"] for a in answers] == [True, True]
    assert [a["content"][0]["text"] for a in answers] == [
        "这次调用没带调用号，DQX 不收。",
        "这个会话不是这个 bot 的，DQX 不收。",
    ]


async def test_over_the_link_a_step_is_done_once_and_a_lost_one_stays_lost(
    mac: Mac, relay: Relay
) -> None:
    dqx = DQX(relay)
    home = Home(mac.folder / "home")
    home.prepare()

    def program() -> Program:
        return Program(home, lambda _: None, codex=mac.setup, now=time.time, retry=FAST)

    def codex(id: str, params: dict[str, Any], wait: float) -> dict[str, Any]:
        return {"id": id, "kind": "codex", "params": params, "wait": wait}

    async with asyncio.timeout(30), running(dqx.host.run()):
        await program().pair(dqx.uri())
        assert (await program().manifest())["runners"] == [
            {"id": "codex", "available": True, "hint": ""}
        ]
        async with running(program().run()):
            await until(lambda: len(dqx.told("computer.hello")) == 1)
            final = {"kind": "final", "text": "你说 你好；之前 "}
            hello = codex("t1:5", step("你好"), 10)
            assert await dqx.ask("work.start", hello) == {
                "state": "done",
                "result": final,
            }
            assert await dqx.ask("work.start", hello) == {
                "state": "done",
                "result": final,
            }
            waiting = codex("t2:9", step("等插话", turn="t2"), 0)
            assert await dqx.ask("work.start", waiting) == {"state": "running"}
            await until(lambda: len(mac.journal("prompt")) == 2)
            # A stop can also pass the start on the way to this Mac.
            assert await dqx.ask("work.cancel", {"id": "t4:3", "kind": "codex"}) == {
                "state": "stopped"
            }
        # Stopped as on SIGTERM, with Codex halfway through the step.
        async with running(program().run()):
            await until(lambda: len(dqx.told("computer.hello")) == 2)
            late = codex("t4:3", step("你好", turn="t4"), 10)
            assert await dqx.ask("work.start", late) == {"state": "stopped"}
            assert await dqx.ask("work.get", {"id": "t2:9"}) == {"state": "lost"}
            assert await dqx.ask("work.start", waiting) == {"state": "lost"}
            assert len(mac.journal("prompt")) == 2
            # work.cancel of a Codex step cancels Codex's turn on the Mac.
            again = codex("t3:4", step("等插话", turn="t3"), 0)
            assert await dqx.ask("work.start", again) == {"state": "running"}
            await until(lambda: len(mac.journal("prompt")) == 3)
            cancels = len(mac.journal("cancel"))
            stopped = {"state": "stopped"}
            assert await dqx.ask("work.cancel", {"id": "t3:4"}) == stopped
            await until(lambda: len(mac.journal("cancel")) == cancels + 1)
            await until(lambda: mac.journal()[-1]["kind"] == "stop")
    assert mac.journal("stop")[-1]["reason"] == "cancelled"
