"""The steps of DQX's Codex bots, run through codex-acp on this Mac.

This program is the ACP client of codex-acp (`@agentclientprotocol/codex-acp`), and the
`dqx` MCP server Codex calls DQX's tools through. Each step DQX sends delivers new messages
and tool results to Codex, and ends at the first of: Codex calls a DQX tool (that call stays
open until a later step brings its result), Codex answers, or an error.

What codex-acp 2.16.1 does, measured on 12-18 (COMPUTERS.md §3.6 and a later probe), and
what follows from it here:
- One adapter process starts the `dqx` server from CODEX_CONFIG once for all its sessions,
  and calls initialize and tools/list once, at its first session/new, before any prompt.
  Neither carries a session, and tools/list_changed is untested. So each Codex bot gets its
  own adapter, started with that bot's tools, and the bridge's arguments name the bot.
- A new adapter starts a new server, which lists again, and session/resume in it keeps the
  conversation, config and persona without replaying a call. So a step whose tools differ
  from what its adapter listed replaces the adapter, but only once no DQX call is open and
  no prompt runs for that bot; until then the old list stays.
- tools/call's `_meta` has sessionId and callId, and callId equals the ACP toolCallId. A
  call reaches DQX only if its tool is in the current step's set and its session is the
  bot's.
- MCP servers given at session/new replace the configured one and lose tool_timeout_sec, so
  DQX's server lives in CODEX_CONFIG with a 12-hour timeout, how long a turn waits (8.5).
- Codex asks permission before every MCP call (`is_mcp_tool_approval`; the server name is
  only in the earlier tool_call's rawInput). DQX's gate decides for DQX's tools, so those
  are allowed here. Everything else is refused, the turn is cancelled, and the step ends
  with an error.
- An unpinned session runs at xhigh with full access, so every session is pinned at
  session/new and its reported values are checked after session/new and session/resume.
"""

import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import sys
from collections.abc import Awaitable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .log import Log

type Params = dict[str, Any]

VERSION = "2.16.1"
INSTALL = (
    f"npm i -g @agentclientprotocol/codex-acp@{VERSION}"
    " --registry=https://registry.npmjs.org/"
)
PINS = {"model": "gpt-6.3-astra", "reasoning_effort": "low", "mode": "workspace-write"}
TOOL_TIMEOUT = 12 * 3600
BRIDGE = Path(__file__).with_name("bridge.py")
# How long one ACP request may take; a prompt has no bound.
CALL = 120.0
# How long a cancelled prompt may take to end before its adapter is stopped.
STOP = 5.0
_LIMIT = 16 * 1024 * 1024
# macOS refuses a longer unix socket path.
_SOCKET_PATH = 103
_BOT = re.compile(r"[a-z][a-z0-9-]{0,31}")
_STEP = {"key", "turn", "bot", "persona", "messages", "results", "tools"}


class InvalidStep(Exception):
    """A codex step's params are not what DQX sends."""


class Interrupted(Exception):
    """codex-acp ended while a step waited on Codex, so how far Codex got is unknown."""


class _Ended(Exception):
    """The adapter process is gone."""


class _Refused(Exception):
    """An ACP request came back with an error."""


@dataclass(frozen=True)
class Setup:
    """How to start codex-acp on this Mac, and where its sessions work."""

    # None when codex-acp is not installed.
    command: tuple[str, ...] | None
    socket: Path
    workdirs: Path

    @classmethod
    def find(cls, home: Path) -> "Setup":
        """`$DQX_CODEX_ACP`, else `codex-acp` on PATH; the socket in the program's
        folder; each bot works in `~/DQX/<bot>`."""
        path = os.environ.get("DQX_CODEX_ACP") or shutil.which("codex-acp")
        usable = path is not None and os.access(path, os.X_OK)
        return cls(
            (path,) if usable and path else None,
            home / "codex.sock",
            Path.home() / "DQX",
        )

    def runner(self) -> Params:
        """The manifest's entry for Codex."""
        if self.command is None:
            hint = f"这台 Mac 上没有 codex-acp。在终端里运行 {INSTALL}，再重开 DQX。"
            return {"id": "codex", "available": False, "hint": hint}
        return {"id": "codex", "available": True, "hint": ""}


def check(params: object) -> Params:
    """A codex step's params as DQX must send them; raises InvalidStep saying what is
    wrong. The bot name becomes a folder name, so it gets DQX's own bot-name rule."""
    if not isinstance(params, dict) or set(params) != _STEP:
        raise InvalidStep(f"A codex step has exactly {', '.join(sorted(_STEP))}")
    if not all(
        isinstance(params[key], str) and 0 < len(params[key]) <= 300
        for key in ("key", "turn")
    ):
        raise InvalidStep("key and turn are short texts")
    if not isinstance(params["bot"], str) or not _BOT.fullmatch(params["bot"]):
        raise InvalidStep("bot is a bot name")
    if not isinstance(params["persona"], str):
        raise InvalidStep("persona is text")
    messages, results, tools = params["messages"], params["results"], params["tools"]
    if not isinstance(messages, list) or not all(isinstance(m, str) for m in messages):
        raise InvalidStep("messages is a list of texts")
    if not isinstance(results, list) or not all(_result(r) for r in results):
        raise InvalidStep("A result is {id, name, content, is_error}")
    if not isinstance(tools, list) or not all(_tool(t) for t in tools):
        raise InvalidStep("A tool is {name, description, input_schema}")
    if len({tool["name"] for tool in tools}) != len(tools):
        raise InvalidStep("Two tools have the same name")
    return params


def _result(result: object) -> bool:
    return (
        isinstance(result, dict)
        and set(result) == {"id", "name", "content", "is_error"}
        and all(isinstance(result[key], str) for key in ("id", "name", "content"))
        and type(result["is_error"]) is bool
    )


def _tool(tool: object) -> bool:
    return (
        isinstance(tool, dict)
        and set(tool) == {"name", "description", "input_schema"}
        and isinstance(tool["name"], str)
        and isinstance(tool["description"], str)
        and isinstance(tool["input_schema"], dict)
        and tool["input_schema"].get("type") == "object"
    )


def _error(message: str) -> Params:
    return {"kind": "error", "message": message}


def _content(text: str, is_error: bool) -> Params:
    """A tools/call result as MCP has it."""
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _told(result: Params) -> str:
    """A DQX result whose call is no longer open, as a message Codex can read."""
    how = "出错了" if result["is_error"] else "做完了"
    return (
        f"你之前调的 DQX 工具 {result['name']}（调用号 {result['id']}）在 DQX 那边{how}。"
        "那次调用在你这边已经断了，不要再调一次。结果如下：\n" + result["content"]
    )


def _unpinned(answer: Params) -> str | None:
    """Why a session's reported settings differ from PINS, or None if they do not."""
    current = {
        option.get("id"): option.get("currentValue")
        for option in answer.get("configOptions") or []
        if isinstance(option, dict)
    }
    wrong = [
        f"{key} 是 {current.get(key)}，要 {value}"
        for key, value in PINS.items()
        if current.get(key) != value
    ]
    if not wrong:
        return None
    return f"Codex 的设置和 DQX 定的不一样（{'；'.join(wrong)}），这一步没交给 Codex。"


def _what(call: Params, raw: Params) -> str:
    """What Codex wanted to do, in its own words, for the refusal."""
    command = raw.get("command")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    text = call.get("title") or command or call.get("toolCallId") or "没说是什么"
    return str(text)[:200]


class _Mcp:
    """One bridge's connection: Codex's MCP client for one adapter."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    async def answer(self, request: object, result: Params) -> None:
        await self._send({"jsonrpc": "2.0", "id": request, "result": result})

    async def refuse(self, request: object, code: int, message: str) -> None:
        error = {"code": code, "message": message}
        await self._send({"jsonrpc": "2.0", "id": request, "error": error})

    async def _send(self, message: Params) -> None:
        try:
            self.writer.write((json.dumps(message) + "\n").encode())
            await self.writer.drain()
        except ConnectionError:
            # The bridge is gone, and with it the call; Codex hears nothing either way.
            pass


@dataclass
class _Held:
    """A DQX tool call Codex is waiting on."""

    id: str
    request: object
    mcp: _Mcp


class _Session:
    """One Codex (ACP) session, which continues one DQX thread."""

    def __init__(self, key: str, id: str) -> None:
        self.key = key
        self.id = id
        self.tools: frozenset[str] = frozenset()
        # The DQX turn whose messages started the running prompt.
        self.turn = ""
        self.prompt: asyncio.Task[None] | None = None
        # Set while DQX no longer waits for the running prompt: nothing it does counts.
        self.closing = False
        self.text: list[str] = []
        # toolCallId -> rawInput, from tool_call updates: permission requests lack it.
        self.calls: dict[str, Params] = {}
        self.held: dict[str, _Held] = {}
        self.outcomes: list[Params] = []
        self.changed = asyncio.Event()
        self.ended = False

    def begin(self, turn: str) -> None:
        """Forget what an earlier prompt left behind; a new one starts for `turn`."""
        self.turn = turn
        self.closing = False
        self.text.clear()
        self.calls.clear()
        self.outcomes.clear()

    def push(self, outcome: Params) -> None:
        self.outcomes.append(outcome)
        self.changed.set()

    def said(self) -> str:
        """What Codex said since the last outcome."""
        text = "".join(self.text)
        self.text.clear()
        return text

    async def next(self) -> Params:
        """The oldest outcome no step has taken; raises Interrupted if the adapter ends
        first."""
        while True:
            if self.outcomes:
                return self.outcomes.pop(0)
            if self.ended:
                raise Interrupted("codex-acp 在这一步中途退出了")
            self.changed.clear()
            await self.changed.wait()


class _Adapter:
    """One codex-acp process, serving one bot with the tools it was started with."""

    def __init__(
        self,
        bot: str,
        tools: list[Params],
        token: str,
        process: asyncio.subprocess.Process,
    ) -> None:
        self.bot = bot
        self.tools = tools
        self.token = token
        self.process = process
        self.sessions: dict[str, _Session] = {}
        self.by_id: dict[str, _Session] = {}
        self.ended = asyncio.Event()
        self._next = 0
        self._pending: dict[int, asyncio.Future[Params]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._reader = asyncio.create_task(self._read())

    def busy(self) -> bool:
        """Whether replacing this process now would cut off a running prompt or an open
        DQX call."""
        return any(s.prompt is not None or s.held for s in self.sessions.values())

    async def call(
        self,
        method: str,
        params: Params,
        timeout: float | None = CALL,  # noqa: ASYNC109 - None is for a whole prompt
    ) -> Params:
        """The result of one ACP request. Raises _Refused, _Ended or TimeoutError."""
        if self.ended.is_set():
            raise _Ended
        self._next += 1
        request = self._next
        future = asyncio.get_running_loop().create_future()
        self._pending[request] = future
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": request, "method": method, "params": params}
            )
            async with asyncio.timeout(timeout):
                answer = await future
        finally:
            self._pending.pop(request, None)
        if "error" in answer:
            error = answer["error"]
            raise _Refused(error.get("message") if isinstance(error, dict) else error)
        result = answer.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: Params) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def later(self, method: str, params: Params) -> None:
        """Notify once the current message has gone out."""
        task = asyncio.create_task(self._quiet(self.notify(method, params)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """End the process and everything it started."""
        stdin = self.process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()
        try:
            async with asyncio.timeout(STOP):
                await self.process.wait()
        except TimeoutError:
            pass
        self._kill()
        await self.process.wait()
        await asyncio.wait({self._reader})

    async def _send(self, message: Params) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        try:
            stdin.write((json.dumps(message) + "\n").encode())
            await stdin.drain()
        except (ConnectionError, RuntimeError):
            raise _Ended from None

    async def _read(self) -> None:
        stdout = self.process.stdout
        assert stdout is not None
        try:
            while line := await stdout.readline():
                self._take(json.loads(line))
        except (ValueError, ConnectionError):
            # Not JSON-RPC, or the pipe broke: either way nothing more can be read.
            pass
        finally:
            self._end()

    def _take(self, message: Params) -> None:
        method = message.get("method")
        if method is None:
            request = message.get("id")
            future = self._pending.get(request) if isinstance(request, int) else None
            if future is not None and not future.done():
                future.set_result(message)
        elif "id" in message:
            task = asyncio.create_task(self._quiet(self._answer(message)))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif method == "session/update":
            self._update(message.get("params") or {})

    async def _answer(self, message: Params) -> None:
        params = message.get("params") or {}
        if message["method"] == "session/request_permission":
            result = self._permission(params)
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        else:
            error = {"code": -32601, "message": "Method not found"}
            reply = {"jsonrpc": "2.0", "id": message["id"], "error": error}
        await self._send(reply)

    def _permission(self, params: Params) -> Params:
        session = self.by_id.get(str(params.get("sessionId")))
        call = params.get("toolCall") or {}
        raw = session.calls.get(str(call.get("toolCallId")), {}) if session else {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        dqx = (params.get("_meta") or {}).get("is_mcp_tool_approval") and raw.get(
            "server"
        ) == "dqx"
        allow = next((o for o in options if o.get("kind") == "allow_once"), None)
        if session is not None and not session.closing and dqx and allow:
            return {"outcome": {"outcome": "selected", "optionId": allow["optionId"]}}
        if session is not None and session.prompt is not None and not session.closing:
            # Refusing can let Codex carry on another way; DQX is told the step failed,
            # so the turn must end here.
            session.closing = True
            session.push(
                _error(f"Codex 想在 Mac 上做超出权限的事，已拒绝：{_what(call, raw)}")
            )
            self.later("session/cancel", {"sessionId": session.id})
        reject = next(
            (o for o in options if str(o.get("kind", "")).startswith("reject")), None
        )
        if reject is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": reject["optionId"]}}

    def _update(self, params: Params) -> None:
        session = self.by_id.get(str(params.get("sessionId")))
        update = params.get("update") or {}
        if session is None or not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                session.text.append(content["text"])
        elif kind in {"tool_call", "tool_call_update"} and isinstance(
            update.get("rawInput"), dict
        ):
            session.calls[str(update.get("toolCallId"))] = update["rawInput"]

    def _end(self) -> None:
        self.ended.set()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(_Ended())
        for session in self.sessions.values():
            session.ended = True
            session.held.clear()
            session.changed.set()
        # The adapter's own process group. The real codex-acp left Codex in a group of
        # its own on 12-18; Codex and the bridges end once their stdin closes.
        self._kill()

    def _kill(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    async def _quiet(self, sending: Awaitable[None]) -> None:
        try:
            await sending
        except _Ended:
            pass


class Codex:
    """The Codex bots' adapters and the MCP server their bridges connect to."""

    def __init__(self, setup: Setup, log: Log) -> None:
        self._setup = setup
        self._log = log
        self._adapters: dict[str, _Adapter] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.StreamWriter] = set()

    async def step(self, params: Params) -> Params:
        """Deliver one step to the bot's Codex and return the first outcome:
        `{kind: "tool", id, name, arguments, text?}`, `{kind: "final", text}` or
        `{kind: "error", message}`. Raises Interrupted if codex-acp ends while the step
        waits on Codex."""
        lock = self._locks.setdefault(params["bot"], asyncio.Lock())
        session: _Session | None = None
        try:
            async with lock:
                prepared = await self._prepare(params)
            if isinstance(prepared, dict):
                return prepared
            session = prepared
            return await session.next()
        except asyncio.CancelledError:
            # DQX stopped this step: Codex must not go on with it.
            adapter = self._adapters.get(params["bot"])
            if session is not None and adapter is not None:
                async with lock:
                    await self._abandon(adapter, session)
            raise

    async def cancel(self, turn: str) -> None:
        # The work already answered "tool", but the ACP prompt still waits on
        # that tool's result. A late cancellation must not hit a newer prompt.
        for bot, adapter in list(self._adapters.items()):
            for session in list(adapter.sessions.values()):
                if session.turn != turn:
                    continue
                async with self._locks[bot]:
                    if session.turn == turn and session.prompt is not None:
                        await self._abandon(adapter, session)
                return

    async def close(self) -> None:
        for adapter in self._adapters.values():
            await adapter.stop()
        if self._server is not None:
            self._server.close()
            for writer in list(self._connections):
                writer.close()
            await self._server.wait_closed()
            self._setup.socket.unlink(missing_ok=True)

    async def _prepare(self, params: Params) -> _Session | Params:
        """Open the session and deliver the step's messages and results; an error
        outcome if that cannot be done."""
        try:
            adapter = await self._adapter(params["bot"], params["tools"])
            session = await self._open(adapter, params)
            if isinstance(session, dict):
                return session
            session.tools = frozenset(tool["name"] for tool in params["tools"])
            if session.prompt is not None and session.turn != params["turn"]:
                # Left over from a DQX turn that ended without Codex's answer.
                await self._abandon(adapter, session)
            return await self._deliver(adapter, session, params)
        except (_Refused, _Ended, TimeoutError, OSError) as error:
            return _error(f"没能把这一步交给 Codex：{error or type(error).__name__}")

    async def _adapter(self, bot: str, tools: list[Params]) -> _Adapter:
        adapter = self._adapters.get(bot)
        if adapter is not None and not adapter.ended.is_set():
            if adapter.tools == tools or adapter.busy():
                return adapter
            await adapter.stop()
        return await self._start(bot, tools)

    async def _start(self, bot: str, tools: list[Params]) -> _Adapter:
        if self._setup.command is None:
            raise OSError("这台 Mac 上没有 codex-acp")
        await self._listen()
        token = secrets.token_hex(16)
        bridge = ["-I", str(BRIDGE), str(self._setup.socket), bot, token]
        server = {"command": sys.executable, "args": bridge}
        config = {"mcp_servers": {"dqx": server | {"tool_timeout_sec": TOOL_TIMEOUT}}}
        process = await asyncio.create_subprocess_exec(
            *self._setup.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=os.environ | {"CODEX_CONFIG": json.dumps(config)},
            # Its own process group, so stopping it stops whatever stays in that group.
            start_new_session=True,
            limit=_LIMIT,
        )
        adapter = _Adapter(bot, tools, token, process)
        # Known before it starts the bridge, which says hello with this token.
        self._adapters[bot] = adapter
        capabilities = {"fs": {"readTextFile": False, "writeTextFile": False}}
        try:
            await adapter.call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": capabilities | {"terminal": False},
                },
            )
        except BaseException:
            await adapter.stop()
            raise
        return adapter

    async def _open(self, adapter: _Adapter, params: Params) -> _Session | Params:
        """The session for the step's DQX thread, opened in this adapter if needed."""
        key = params["key"]
        session = adapter.sessions.get(key)
        if session is not None:
            return session
        self._setup.workdirs.mkdir(mode=0o700, parents=True, exist_ok=True)
        cwd = self._setup.workdirs / params["bot"]
        cwd.mkdir(mode=0o700, exist_ok=True)
        known = await self._log.session(key)
        # Sent on resume too: a new codex-acp process keeps neither from session/new.
        setting = {
            "cwd": str(cwd),
            "mcpServers": [],
            "systemPrompt": {
                "mode": "append",
                "content": [{"type": "text", "text": params["persona"]}],
            },
            "configOptions": [
                {"configId": name, "value": value} for name, value in PINS.items()
            ],
        }
        if known is None:
            try:
                answer = await adapter.call("session/new", setting)
            except _Refused as error:
                return _error(f"Codex 开不了新对话：{error}")
            id = answer.get("sessionId")
            if not isinstance(id, str) or not id:
                return _error("codex-acp 开了对话却没给会话号。")
            if wrong := _unpinned(answer):
                return _error(wrong)
            await self._log.keep_session(key, id)
        else:
            try:
                answer = await adapter.call(
                    "session/resume", {"sessionId": known} | setting
                )
            except _Refused as error:
                await self._log.keep_session(key, None)
                return _error(
                    f"Codex 续不上原来的对话（{error}）。再发一条会开一个新的 Codex 对话。"
                )
            if wrong := _unpinned(answer):
                return _error(wrong)
            id = known
        session = adapter.sessions[key] = adapter.by_id[id] = _Session(key, id)
        return session

    async def _deliver(
        self, adapter: _Adapter, session: _Session, params: Params
    ) -> _Session | Params:
        open_calls = [r for r in params["results"] if r["id"] in session.held]
        texts = [_told(r) for r in params["results"] if r["id"] not in session.held]
        texts += params["messages"]
        failed = None
        if texts:
            blocks = [{"type": "text", "text": text} for text in texts]
            if session.prompt is not None:
                # Before the results, while Codex still waits on them, so the running
                # prompt cannot end in between.
                try:
                    await adapter.call(
                        "_session/steering", {"sessionId": session.id, "prompt": blocks}
                    )
                except _Refused as error:
                    failed = _error(f"Codex 没收下这条插话：{error}")
            else:
                session.begin(params["turn"])
                session.prompt = asyncio.create_task(
                    self._prompt(adapter, session, blocks)
                )
        for result in open_calls:
            held = session.held.pop(result["id"])
            await held.mcp.answer(
                held.request, _content(result["content"], result["is_error"])
            )
        if failed is not None:
            return failed
        if not (texts or open_calls or session.prompt or session.outcomes):
            return _error("这一步没有要交给 Codex 的内容。")
        return session

    async def _prompt(
        self, adapter: _Adapter, session: _Session, blocks: list[Params]
    ) -> None:
        try:
            answer = await adapter.call(
                "session/prompt", {"sessionId": session.id, "prompt": blocks}, None
            )
            stop = answer.get("stopReason")
            if stop == "end_turn":
                outcome = {"kind": "final", "text": session.said()}
            elif stop == "cancelled":
                outcome = _error("Codex 这一步被取消了。")
            else:
                outcome = _error(f"Codex 没答完就停了（{stop}）。")
        except _Refused as error:
            outcome = _error(f"Codex 这一步出错了：{error}")
        except _Ended:
            # The adapter's end already told every waiting step.
            return
        finally:
            session.prompt = None
        if session.closing:
            session.closing = False
            return
        session.push(outcome)

    async def _abandon(self, adapter: _Adapter, session: _Session) -> None:
        """Cancel a prompt DQX no longer waits for, and drop what it left behind."""
        prompt = session.prompt
        if prompt is not None:
            session.closing = True
            try:
                await adapter.notify("session/cancel", {"sessionId": session.id})
            except _Ended:
                pass
            done, _ = await asyncio.wait({prompt}, timeout=STOP)
            if not done:
                # It ignores the cancel; the next step resumes in a new adapter.
                await adapter.stop()
        session.held.clear()
        session.outcomes.clear()

    # The MCP server

    async def _listen(self) -> None:
        if self._server is not None:
            return
        path = self._setup.socket
        if len(os.fsencode(path)) > _SOCKET_PATH:
            raise OSError(f"The socket path is too long for macOS: {path}")
        path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._serve, path=str(path), limit=_LIMIT
        )
        path.chmod(0o600)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._connections.add(writer)
        mcp = _Mcp(writer)
        try:
            hello = json.loads(await reader.readline() or b"{}")
            if not isinstance(hello, dict):
                return
            adapter = self._adapters.get(str(hello.get("bot")))
            # A bridge of a replaced adapter, or anything else, is not let in.
            if adapter is None or not hmac.compare_digest(
                adapter.token, str(hello.get("token"))
            ):
                return
            while line := await reader.readline():
                await self._mcp(adapter, mcp, json.loads(line))
        except (ValueError, ConnectionError):
            pass
        finally:
            self._connections.discard(writer)
            writer.close()

    async def _mcp(self, adapter: _Adapter, mcp: _Mcp, message: Params) -> None:
        method, request = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            await mcp.answer(
                request,
                {
                    "protocolVersion": params.get("protocolVersion"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "dqx", "version": "1"},
                },
            )
        elif method == "tools/list":
            tools = [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "inputSchema": tool["input_schema"],
                }
                for tool in adapter.tools
            ]
            await mcp.answer(request, {"tools": tools})
        elif method == "tools/call":
            await self._call(adapter, mcp, request, params)
        elif method == "notifications/cancelled":
            self._cancelled(adapter, mcp, params.get("requestId"))
        elif method == "ping":
            await mcp.answer(request, {})
        elif request is not None:
            await mcp.refuse(request, -32601, f"DQX does not answer {method}")

    async def _call(
        self, adapter: _Adapter, mcp: _Mcp, request: object, params: Params
    ) -> None:
        """Hold a DQX tool call open as the session's next outcome, or refuse it."""
        meta = params.get("_meta") or {}
        id, name = meta.get("callId"), params.get("name")
        arguments = params.get("arguments") or {}
        session = adapter.by_id.get(str(meta.get("sessionId")))
        refusal = None
        if not isinstance(id, str) or not id:
            refusal = "这次调用没带调用号，DQX 不收。"
        elif session is None:
            refusal = "这个会话不是这个 bot 的，DQX 不收。"
        elif name not in session.tools or not isinstance(arguments, dict):
            refusal = f"这个 bot 没有 {name} 这个工具。"
        elif session.prompt is None or session.closing or id in session.held:
            refusal = "DQX 现在不等这次调用。"
        if refusal is not None or session is None:
            await mcp.answer(request, _content(refusal or "", True))
            return
        assert isinstance(id, str)
        session.held[id] = _Held(id, request, mcp)
        outcome = {"kind": "tool", "id": id, "name": name, "arguments": arguments}
        if text := session.said():
            outcome["text"] = text
        session.push(outcome)

    def _cancelled(self, adapter: _Adapter, mcp: _Mcp, request: object) -> None:
        """Codex gave up on a call (its timeout, or its turn ended): drop it. A result
        DQX sends later goes to Codex as a message."""
        for session in adapter.sessions.values():
            for held in list(session.held.values()):
                if held.mcp is mcp and held.request == request:
                    del session.held[held.id]
                    session.outcomes = [
                        o for o in session.outcomes if o.get("id") != held.id
                    ]
