"""A stand-in for codex-acp in the Codex tests and `evals/codex_bot.py`. It speaks only the
part of ACP the Mac program uses and plays Codex from a JSON script, so no test spends the
owner's Codex quota.

Like codex-acp 2.16.1, it starts the `dqx` MCP server from `CODEX_CONFIG` once per process,
at the first session/new or session/resume, and lists its tools once. It is strict about
the MCP shapes the real Codex expects, so a wrong shape fails here and not on the Mac.

Environment:
- `FAKE_ACP_STATE`: a folder for the sessions, so session/resume works in a new process,
  and `journal.jsonl`, one line per thing this fake saw or did.
- `FAKE_ACP_SCRIPT`: `{"pins": {configId: value}, "rules": [{"match": text, "do": [...]}]}`.
  `pins` overrides what session/new reports back, `resume_pins` what session/resume does. The first rule whose `match` is in the
  prompt runs; an empty match always matches. Actions:
  - `{"say": text}`: a message chunk.
  - `{"call": tool, "arguments": {}}`: a DQX tool, after asking permission like Codex.
  - `{"exec": command}`: one of Codex's own commands beyond its mode; it asks first.
  - `{"until": "steer"}`: wait for a `_session/steering`.
  - `{"reply": template}`: the answer; `{prompt}`, `{result}`, `{steer}` and `{earlier}`
    (the session's earlier prompts) are filled in.
"""

import asyncio
import json
import os
import sys
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

type Params = dict[str, Any]

STATE = Path(os.environ["FAKE_ACP_STATE"])
SCRIPT: Params = json.loads(Path(os.environ["FAKE_ACP_SCRIPT"]).read_text())
# What a session gets when the client leaves a setting out: Codex's own defaults.
DEFAULTS = {"model": "gpt-6.3-astra", "reasoning_effort": "xhigh", "mode": "full"}
MCP_VERSION = "2025-06-18"


class Broken(Exception):
    """The Mac program sent something the real codex-acp or Codex would not accept."""


def journal(kind: str, **data: object) -> None:
    with (STATE / "journal.jsonl").open("a") as file:
        line = {"pid": os.getpid(), "kind": kind, **data}
        file.write(json.dumps(line, ensure_ascii=False) + "\n")


class Rpc:
    """JSON-RPC, one JSON per line, over a reader and a write function."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        write: Callable[[bytes], Coroutine[Any, Any, None]],
        handle: Callable[[str, Params], Awaitable[Params]] | None = None,
        notice: Callable[[str, Params], None] | None = None,
    ) -> None:
        self._reader = reader
        self._write = write
        self._handle = handle
        self._notice = notice
        self._next = 0
        self._pending: dict[int, asyncio.Future[Params]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    async def serve(self) -> None:
        while line := await self._reader.readline():
            message = json.loads(line)
            if "method" in message and "id" in message:
                task = asyncio.create_task(self._answer(message))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            elif "method" in message:
                if self._notice:
                    self._notice(message["method"], message.get("params") or {})
            else:
                future = self._pending.pop(message["id"], None)
                if future is not None and not future.done():
                    future.set_result(message)

    def request(
        self, method: str, params: Params
    ) -> tuple[int, asyncio.Future[Params]]:
        self._next += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[self._next] = future
        self._send(
            {"jsonrpc": "2.0", "id": self._next, "method": method, "params": params}
        )
        return self._next, future

    async def call(self, method: str, params: Params) -> Params:
        return await self.request(method, params)[1]

    def notify(self, method: str, params: Params) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _send(self, message: Params) -> None:
        task = asyncio.create_task(self._write((json.dumps(message) + "\n").encode()))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, message: Params) -> None:
        assert self._handle is not None
        try:
            result = await self._handle(message["method"], message.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        except LookupError as error:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32002, "message": str(error)},
            }
        except Exception as error:  # noqa: BLE001 - the test reads why from the journal
            # A real Codex would not go on either; ending shows up as a lost step.
            journal("broken", why=repr(error))
            print(f"fake_acp: {error!r}", file=sys.stderr, flush=True)
            os._exit(3)
        self._send(reply)


class Prompt:
    """One running session/prompt."""

    def __init__(self) -> None:
        self.steers: list[str] = []
        self.steered = asyncio.Event()
        self.cancelled = asyncio.Event()


class Fake:
    client: Rpc

    def __init__(self) -> None:
        self.mcp: Rpc | None = None
        self.started = asyncio.Lock()
        self.prompts: dict[str, Prompt] = {}
        self.calls = 0

    # The DQX MCP server

    async def start_mcp(self) -> None:
        async with self.started:
            if self.mcp is not None:
                return
            server = json.loads(os.environ["CODEX_CONFIG"])["mcp_servers"]["dqx"]
            process = await asyncio.create_subprocess_exec(
                server["command"],
                *server["args"],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            assert process.stdin is not None and process.stdout is not None
            stdin = process.stdin

            async def write(data: bytes) -> None:
                stdin.write(data)
                await stdin.drain()

            mcp = Rpc(process.stdout, write)
            asyncio.create_task(mcp.serve())
            # Codex asks this first and goes on when the server does not know it.
            await mcp.call("server/discover", {})
            answer = await mcp.call(
                "initialize",
                {
                    "protocolVersion": MCP_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "fake-codex", "version": "0"},
                },
            )
            result = answer.get("result") or {}
            if result.get(
                "protocolVersion"
            ) != MCP_VERSION or "tools" not in result.get("capabilities", {}):
                raise Broken(f"initialize answered {answer}")
            mcp.notify("notifications/initialized", {})
            listed = (await mcp.call("tools/list", {"_meta": {"progressToken": 0}}))[
                "result"
            ]["tools"]
            for tool in listed:
                if set(tool) != {"name", "description", "inputSchema"} or (
                    tool["inputSchema"].get("type") != "object"
                ):
                    raise Broken(f"tools/list gave {tool}")
            journal(
                "mcp_list",
                tools=[tool["name"] for tool in listed],
                args=server["args"],
                timeout=server.get("tool_timeout_sec"),
            )
            self.mcp = mcp

    # ACP

    async def handle(self, method: str, params: Params) -> Params:
        match method:
            case "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True},
                }
            case "session/new":
                return await self.new(params)
            case "session/resume":
                return await self.resume(params)
            case "session/prompt":
                return await self.prompt(params)
            case "_session/steering":
                return self.steer(params)
        raise LookupError(f"Method not found: {method}")

    def notice(self, method: str, params: Params) -> None:
        if method == "session/cancel":
            journal("cancel", session=params["sessionId"])
            prompt = self.prompts.get(params["sessionId"])
            if prompt is not None:
                prompt.cancelled.set()

    async def new(self, params: Params) -> Params:
        if params.get("mcpServers") != []:
            raise Broken("mcpServers in session/new would replace CODEX_CONFIG's DQX")
        config = DEFAULTS | pinned(params) | SCRIPT.get("pins", {})
        session = {
            "id": str(uuid.uuid4()),
            "cwd": params["cwd"],
            "persona": persona(params),
            "config": config,
            "prompts": [],
        }
        save(session)
        journal("new", session=session["id"], cwd=session["cwd"], config=config)
        await self.start_mcp()
        return {"sessionId": session["id"], "configOptions": options(config)}

    async def resume(self, params: Params) -> Params:
        if params.get("mcpServers") != []:
            raise Broken(
                "mcpServers in session/resume would replace CODEX_CONFIG's DQX"
            )
        path = STATE / "sessions" / f"{params['sessionId']}.json"
        if not path.exists():
            raise LookupError(f"Resource not found: {params['sessionId']}")
        session = json.loads(path.read_text())
        # As codex-acp 2.16.1 does in a new process: the session's settings are what
        # this request sets over Codex's defaults, and the developer instructions are
        # this request's systemPrompt. Nothing from session/new carries over.
        session["config"] = DEFAULTS | pinned(params) | SCRIPT.get("resume_pins", {})
        session["persona"] = persona(params)
        save(session)
        journal(
            "resume",
            session=session["id"],
            config=session["config"],
            persona=session["persona"],
        )
        await self.start_mcp()
        return {"configOptions": options(session["config"])}

    def steer(self, params: Params) -> Params:
        prompt = self.prompts.get(params["sessionId"])
        if prompt is None:
            raise LookupError("No turn is running")
        texts = [block["text"] for block in params["prompt"]]
        journal("steer", session=params["sessionId"], texts=texts)
        prompt.steers.extend(texts)
        prompt.steered.set()
        return {}

    async def prompt(self, params: Params) -> Params:
        sid = params["sessionId"]
        session = json.loads((STATE / "sessions" / f"{sid}.json").read_text())
        text = "\n".join(block["text"] for block in params["prompt"])
        journal("prompt", session=sid, text=text)
        rule = next(r for r in SCRIPT["rules"] if r["match"] in text)
        prompt = self.prompts[sid] = Prompt()
        context = {
            "prompt": text,
            "result": "",
            "earlier": " | ".join(session["prompts"]),
        }
        try:
            stop = await self.play(sid, rule["do"], prompt, context)
        finally:
            del self.prompts[sid]
        session["prompts"].append(text)
        save(session)
        journal("stop", session=sid, reason=stop)
        return {"stopReason": stop}

    async def play(
        self, sid: str, actions: list[Params], prompt: Prompt, context: dict[str, str]
    ) -> str:
        for action in actions:
            if prompt.cancelled.is_set():
                return "cancelled"
            if "say" in action:
                self.say(sid, action["say"])
            elif "call" in action:
                outcome = await self.call(
                    sid, action["call"], action["arguments"], prompt
                )
                if outcome is None:
                    return "cancelled"
                context["result"] = outcome
            elif "exec" in action:
                allowed, _ = await self.ask(sid, action["exec"], mcp=False)
                if not allowed:
                    journal("exec_refused", session=sid, command=action["exec"])
                    return "cancelled"
            elif action.get("until") == "steer":
                if not await first(prompt.steered.wait(), prompt.cancelled.wait()):
                    return "cancelled"
            else:
                filled = context | {"steer": " / ".join(prompt.steers)}
                self.say(sid, action["reply"].format(**filled))
        return "end_turn"

    def say(self, sid: str, text: str) -> None:
        update = {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        }
        self.client.notify("session/update", {"sessionId": sid, "update": update})

    async def ask(self, sid: str, what: str, *, mcp: bool) -> tuple[bool, str]:
        """Announce a tool call and ask permission, as codex-acp does. Returns whether the
        client allowed it, and the call's id. The server name is only in the announced
        rawInput."""
        call = f"exec-{uuid.uuid4()}"
        self.calls += 1
        raw = (
            {"server": "dqx", "tool": what, "arguments": {}}
            if mcp
            else {"command": ["/bin/zsh", "-lc", what]}
        )
        update = {
            "sessionUpdate": "tool_call",
            "toolCallId": call,
            "title": what,
            "kind": "other" if mcp else "execute",
            "status": "pending",
            "rawInput": raw,
        }
        self.client.notify("session/update", {"sessionId": sid, "update": update})
        options = [
            {"optionId": "approved", "name": "Allow", "kind": "allow_once"},
            *(
                []
                if mcp
                else [
                    {"optionId": "abort", "name": "No, continue", "kind": "reject_once"}
                ]
            ),
            {"optionId": "cancel", "name": "Cancel", "kind": "reject_once"},
        ]
        request: Params = {
            "sessionId": sid,
            "toolCall": {"toolCallId": call, "title": what},
            "options": options,
        }
        if mcp:
            request["_meta"] = {"is_mcp_tool_approval": True}
        answer = (await self.client.call("session/request_permission", request))[
            "result"
        ]
        outcome = answer["outcome"]
        picked = outcome.get("optionId") if outcome["outcome"] == "selected" else None
        journal("permission", session=sid, what=what, mcp=mcp, picked=picked)
        return picked == "approved", call

    async def call(
        self, sid: str, name: str, arguments: Params, prompt: Prompt
    ) -> str | None:
        """Call a DQX tool through the MCP server; None if the turn was cancelled."""
        allowed, call_id = await self.ask(sid, name, mcp=True)
        if not allowed:
            return "（工具调用被拒绝）"
        assert self.mcp is not None
        meta = {
            "callId": call_id,
            "sessionId": sid,
            "threadId": sid,
            "itemId": f"ctc_{self.calls}",
            "progressToken": self.calls,
        }
        journal("mcp_call", session=sid, name=name, call=call_id)
        request, answer = self.mcp.request(
            "tools/call", {"name": name, "arguments": arguments, "_meta": meta}
        )
        cancelled = asyncio.create_task(prompt.cancelled.wait())
        done, _ = await asyncio.wait(
            {answer, cancelled}, return_when=asyncio.FIRST_COMPLETED
        )
        cancelled.cancel()
        if answer not in done:
            self.mcp.notify(
                "notifications/cancelled",
                {"requestId": request, "reason": "MCP request cancelled by caller"},
            )
            return None
        result = answer.result().get("result")
        if (
            not isinstance(result, dict)
            or type(result.get("isError")) is not bool
            or [block["type"] for block in result.get("content", [])] != ["text"]
        ):
            raise Broken(f"tools/call answered {answer.result()}")
        text = result["content"][0]["text"]
        journal(
            "mcp_result", session=sid, name=name, text=text, error=result["isError"]
        )
        return text


def options(config: dict[str, str]) -> list[Params]:
    return [
        {"id": key, "name": key, "type": "select", "currentValue": value}
        for key, value in config.items()
    ]


def pinned(params: Params) -> dict[str, str]:
    return {pin["configId"]: pin["value"] for pin in params.get("configOptions", [])}


def persona(params: Params) -> str:
    prompt = params["systemPrompt"]
    if prompt["mode"] != "append" or prompt["content"][0]["type"] != "text":
        raise Broken(f"systemPrompt is {prompt}")
    return prompt["content"][0]["text"]


def save(session: Params) -> None:
    folder = STATE / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session['id']}.json").write_text(
        json.dumps(session, ensure_ascii=False)
    )


async def first(*waits: Awaitable[Any]) -> bool:
    """Whether the first of `waits` finished first."""
    tasks = [asyncio.ensure_future(wait) for wait in waits]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    return tasks[0] in done


async def main() -> None:
    journal("start", pgid=os.getpgid(0))
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 24)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )

    async def write(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    fake = Fake()
    fake.client = Rpc(reader, write, fake.handle, fake.notice)
    await fake.client.serve()


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True)
    asyncio.run(main())
