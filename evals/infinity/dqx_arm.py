"""One task through DQX's own loop, runtime and browser tools, without a gate.

Reads the task as JSON on stdin and prints one JSON line. `dqx` and `computer`
come from the arm's commit, which the caller puts first on PYTHONPATH.
"""

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

import dqx
from dqx.app.bots import Bots
from dqx.app.takeover import BrowserTools
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.model.client import Client, ModelError
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event
from evals.infinity.meter import Meter

type Data = dict[str, Any]

# browser-use tells its model the step limit and reports success as a flag. DQX
# is told the same limit and asked to close with the same yes or no.
CLAIM = (
    "\n\nYou can reply at most {limit} times. When you stop, end your last message with the line RESULT: done if the whole "
    "task is completed, or RESULT: not done if any part of it is not."
)
ENDS = {"turn.succeeded", "turn.failed", "turn.cancelled"}


class _Quiet(httpx.AsyncByteStream):
    def __init__(self, inner: httpx.AsyncByteStream) -> None:
        self.inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        rest = b""
        async for chunk in self.inner:
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                yield self.hush(line) + b"\n"
        yield rest

    @staticmethod
    def hush(line: bytes) -> bytes:
        if b"thinking" not in line or not line.startswith(b"data:"):
            return line
        event = json.loads(line[5:])
        for part in (event.get("delta"), event.get("content_block")):
            if isinstance(part, dict) and "thinking" in part:
                part["thinking"] = ""
        return b"data: " + json.dumps(event).encode()

    async def aclose(self) -> None:
        await self.inner.aclose()


class WithoutThinking(httpx.AsyncBaseTransport):
    """Blanks the thinking text this proxy adds to a reply when the model reasoned.

    DQX asks for no thinking and `dqx/model/client.py` fails the whole turn when
    some arrives. That is a fact about the proxy and not about the browser, and
    it is the same for every DQX arm, so it is taken out before DQX sees it.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = _Quiet(response.stream)
        return response


class SystemClock:
    def now(self) -> float:
        return time.time()


async def work(task: Data, folder: Path, socket: Path) -> Data:
    limit = ModelError("Call limit", retryable=False, code="call_limit")
    meter = Meter(folder, task["limit"], limit)
    history: list[Event] = []
    end = "timeout"
    async with (
        httpx.AsyncClient(transport=WithoutThinking(meter), timeout=120) as http,
        SQLiteStore(folder / "store", SystemClock()) as store,
    ):
        model = Client(http, task["proxy"], os.environ["PROXY_API_KEY"], task["model"])
        files = Tools(http, folder / "workspace")
        # Long pages continue in a saved file, so reading files is part of browsing.
        files.definitions = [d for d in files.definitions if d["name"] == "read_file"]
        browser = BrowserTools(store, "dqx", ["localhost"], path=socket)
        tools = Registry(browser, files)
        offered = [d for d in tools.definitions if d["name"] not in task["withhold"]]
        await Bots(store, "dqx").setup(task["model"], [d["name"] for d in offered])
        async with Runtime(
            store,
            ChatAgent(model, offered),
            ToolExecutor(tools, folder / "workspace"),
        ) as runtime:
            started = time.monotonic()
            prompt = task["prompt"] + CLAIM.format(limit=task["limit"])
            turn, _ = await runtime.submit("s", "main", "task", prompt)
            try:
                async with asyncio.timeout(task["timeout"]) as meter.deadline:
                    async with aclosing(runtime.subscribe("s", 0)) as events:
                        async for event in events:
                            if not isinstance(event, Event) or event.turn != turn.id:
                                continue
                            history.append(event)
                            if event.type in ENDS or event.type == "turn.waiting":
                                end = event.type
                                break
            except TimeoutError:
                pass
            seconds = time.monotonic() - started - meter.paused
            if end == "timeout" or end == "turn.waiting":
                await runtime.cancel(turn.id, "stop")
    with (folder / "events.jsonl").open("w") as trace:
        for event in history:
            row = {"at": event.at, "type": event.type, "data": event.data}
            print(json.dumps(row, ensure_ascii=False), file=trace)
    spent = {"end": end, "seconds": seconds, "paused": meter.paused}
    return spent | outcome(history) | browsing(folder)


def outcome(history: list[Event]) -> Data:
    answer, actions = "", 0
    tools: dict[str, int] = {}
    error = None
    for event in history:
        if event.type == "message.committed" and event.data["role"] == "assistant":
            texts = [b["text"] for b in event.data["content"] if b["type"] == "text"]
            answer = "".join(texts) or answer
        elif event.type == "tool.requested":
            name = event.data["name"]
            tools[name] = tools.get(name, 0) + 1
            if name == "browser_steps":
                actions += len(event.data["arguments"].get("steps") or [])
            elif name != "read_file":
                actions += 1
        elif event.type == "turn.failed":
            error = event.data
    last = answer.strip().rsplit("\n", 1)[-1].lower()
    return {
        "answer": answer[-2000:],
        "claimed": "result: done" in last,
        "actions": actions,
        "tools": tools,
        "error": error,
    }


def browsing(folder: Path) -> Data:
    """Seconds spent acting on the page, and seconds spent reading it."""
    path = folder / "browser.jsonl"
    rows = [json.loads(line) for line in path.open()] if path.exists() else []
    acting = sum(row["acting"] for row in rows) / 1000
    return {
        "tool_seconds": acting,
        "page_seconds": sum(row["total"] for row in rows) / 1000 - acting,
    }


async def main() -> None:
    task = json.load(sys.stdin)
    assert dqx.__file__ and Path(dqx.__file__).is_relative_to(task["tree"])
    folder = Path(task["folder"])
    # A macOS socket path has to stay under about 100 bytes.
    with TemporaryDirectory(dir="/tmp", prefix="dqx-") as short:
        socket = Path(short) / "browser.sock"
        setup = {
            "chromium": task["chromium"],
            "server": task["tree"] + "/computer/server.cjs",
            "socket": str(socket),
            "timings": str(folder / "browser.jsonl"),
        }
        with (folder / "browser.log").open("w") as log:
            browser = await asyncio.create_subprocess_exec(
                "node",
                str(Path(__file__).with_name("browser.cjs")),
                json.dumps(setup),
                stdout=asyncio.subprocess.PIPE,
                stderr=log,
            )
        try:
            assert browser.stdout
            version = (await browser.stdout.readline()).decode().strip()
            result = await work(task, folder, socket)
            # The app saves by a request it does not wait for.
            await asyncio.sleep(1)
        finally:
            browser.terminate()
            await browser.wait()
    print(json.dumps(result | {"browser": version}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
