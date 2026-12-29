"""Exercise a real isolated Chromium container, the gate and recovery on a loopback fixture."""

import asyncio
import json
import os
import re
import signal
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from computer import broker, containers
from computer.protocol import REPLY_LIMIT
from dqx.app.bots import Bots
from dqx.app.quarantine import Quarantine
from dqx.app.takeover import BrowserTools, live, reconcile
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, Usage
from dqx.runtime.runtime import Run, Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall
from tests.fake import FakeModel

from .clock import Clock

BOT = "browser-eval"
HOSTS = ["fixtures.test"]


async def claim(runtime: Runtime, key: str) -> Run:
    turn = await runtime.store.start_run(key)
    assert turn
    return Run(
        runtime, turn, await runtime.store.thread_events(turn.session, turn.thread)
    )


async def step(
    runtime: Runtime, run: Run, name: str, approve: bool = False, **args: str
) -> Run:
    await run.reply(
        [{"type": "tool_use", "id": uuid4().hex, "name": name, "input": args}]
    )
    await run.settle()
    if approve:
        (card,) = (await runtime.snapshot("s")).interactions
        assert card["kind"] == "approval" and card["prompt"]["name"] == name
        await runtime.respond(card["id"], uuid4().hex, {"decision": "approve"})
        run = await claim(runtime, run.turn.id)
        await run.settle()
    return run


def ref(run: Run, control: str) -> str:
    """The reference on the last page's line for a control."""
    page = json.loads(content(run))
    match = re.search(r"\[(\w+)\] " + control, page.get("text") or page["changes"])
    assert match, page
    return match[1]


def content(run: Run) -> str:
    return next(
        e.data["result"]["content"]
        for e in reversed(run.history())
        if e.type == "tool.result"
    )


async def sessions(folder: Path, phase: str) -> None:
    async with SQLiteStore(
        folder, Clock({"form": 1, "kill": 2, "recover": 40, "resume": 50}[phase])
    ) as store:
        browser = BrowserTools(store, BOT, HOSTS, path=folder / "control.sock")
        await Bots(store, BOT).setup("script", [d["name"] for d in browser.definitions])
        await Bots(store, BOT).change("PATCH", "fixture", BOT, {"hosts": HOSTS})
        runtime = Runtime(store, ChatAgent(FakeModel()), browser, Policy())
        if phase == "form":
            turn, _ = await runtime.submit("s", "main", "f", "Apply")
            run = await step(
                runtime,
                await claim(runtime, turn.id),
                "browser_open",
                url="http://fixtures.test/jobs",
            )
            submit = ref(run, "button Submit")
            name = ref(run, "textbox Name")
            run = await step(runtime, run, "browser_type", True, ref=name, text="Demo")
            await step(runtime, run, "browser_click", ref=submit)
            (card,) = (await runtime.snapshot("s")).interactions
            assert card["kind"] == "approval"
            await runtime.respond(card["id"], "approve", {"decision": "approve"})
            return
        (turn,) = (await runtime.snapshot("s")).turns
        if phase == "kill":
            await (await claim(runtime, turn.id)).settle()
            raise AssertionError("Expected SIGKILL")
        if phase == "recover":
            await (await claim(runtime, turn.id)).settle()
            (unknown,) = (await runtime.snapshot("s")).interactions
            assert unknown["kind"] == "reconcile"
            model = FakeModel('{"confirmed":true}')
            await reconcile(
                store,
                runtime,
                Quarantine(model, Usage(store), Rates()),
                folder / "control.sock",
            )
            assert "Application received" in str(model.calls)
            run = await claim(runtime, turn.id)
            await run.settle()
            assert "Application received" in content(run)
            run = await step(
                runtime, run, "browser_open", url="http://fixtures.test/login"
            )
            assert json.loads(content(run))["handoffRequired"]
            secret = ref(run, "textbox")
            rejection = await browser.start(
                ToolCall(
                    "q",
                    turn.id,
                    "q",
                    "browser_type",
                    {"ref": secret, "text": "forbidden"},
                    Replay.NEVER,
                )
            )
            assert rejection.is_error and "handoff" in rejection.content
            await step(runtime, run, "hand_over", reason="sign in")
            return
        (card,) = (await runtime.snapshot("s")).interactions
        assert card["kind"] == "handoff"

        async def owner(body: dict[str, Any] | None) -> dict[str, Any]:
            return await live(
                store, card["id"], body, "fixture", folder / "control.sock"
            )

        assert (await owner(None))["image"]
        await owner({"request_id": "focus", "action": "click", "x": 50, "y": 18})
        await owner({"request_id": "login", "action": "type", "text": "fixture-input"})
        await owner({"request_id": "go", "action": "key", "key": "Enter"})
        await runtime.respond(card["id"], "done", {"decision": "done"})
        run = await claim(runtime, turn.id)
        await run.settle()
        assert "Signed in" in content(run), content(run)[:150]
        await run.reply([{"type": "text", "text": "done"}])
        events = await store.events_after("s", 0)
        assert "fixture-input" not in str(events)
        assert sum(e.type == "tool.unknown" for e in events) == 1


async def desk() -> None:
    """Open the owner's desk through control.sock as DQX does, then hang up."""
    r, w = await asyncio.open_unix_connection(broker.SOCKET, limit=REPLY_LIMIT)

    async def send(command: dict[str, Any]) -> dict[str, Any]:
        w.write(json.dumps(command).encode() + b"\n")
        await w.drain()
        frame = json.loads(await asyncio.wait_for(r.readline(), 45))
        assert frame.get("image"), command
        return frame

    try:
        w.write(b'{"desk": true}\n')
        # The lines DQX's Window sends for the Osaka practice and its next step.
        opened = await send({"action": "open", "kind": "osaka", "user": False})
        assert "19:00" not in opened["text"], opened["text"][:150]
        times = await send({"action": "next", "user": False})
        assert "19:00" in times["text"], times["text"][:150]
    finally:
        w.close()
    # EOF within GRACE, or else the broker's rm -f, then docker's own removal.
    left = ("ps", "-aq", "--filter", "label=dqx-next-desk=true")
    async with asyncio.timeout(broker.GRACE + 4):
        while True:
            if not await containers.docker(*left):
                return
            await asyncio.sleep(0.2)


async def main() -> None:
    if len(sys.argv) > 1:
        await sessions(Path(sys.argv[1]), sys.argv[2])
        return
    submits = []

    async def web(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            writer.close()
            return
        path = request.split()[1]
        body = b'<form action="/apply"><input aria-label="Name" name="name"><button>Submit</button></form>'
        if path.startswith(b"/apply?"):
            submits.append(path)
            body = b"Application received"
        if path == b"/login":
            body = b'<form method="post" action="/signed"><input name="secret" type="password"><button>Login</button></form>'
        headers = b""
        if path == b"/signed":
            headers = (
                b"Set-Cookie: fixture=logged-in; Max-Age=3600; Path=/; HttpOnly\r\n"
            )
            body = b"Signed in"
        if path == b"/account":
            body = b"Welcome back" if b"fixture=logged-in" in request else b"Sign in"
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            + headers
            + b"Content-type:text/html\r\nConnection:close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    with TemporaryDirectory() as root:
        folder = Path(root)
        containers.ROOT = folder / "computers"
        broker.SOCKET = folder / "control.sock"
        broker.IMAGE = os.getenv("DQX_BROWSER_IMAGE", broker.IMAGE)
        async with await asyncio.start_server(
            web, "localhost", 0, family=socket.AF_INET
        ) as site:
            server = asyncio.create_task(broker.serve(site.sockets[0].getsockname()[1]))
            try:
                for phase in ("form", "kill", "recover", "resume"):
                    env = os.environ.copy()
                    if phase == "kill":
                        env["DQX_CRASH_AT"] = "browser.executed"
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable, "-m", "evals.computer", root, phase, env=env
                    )
                    assert await proc.wait() == (
                        -signal.SIGKILL if phase == "kill" else 0
                    ), phase
                    print(phase, "ok", flush=True)
                assert submits == [b"/apply?name=Demo"], submits
                print(
                    "one approved submission, one UNKNOWN, password refused, handoff resumed"
                )
                await desk()
                print("desk ok", flush=True)
            finally:
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)
                await broker.BotBrowser(BOT).stop()
            reopened = broker.BotBrowser(BOT, site.sockets[0].getsockname()[1])
            try:
                account = await reopened.execute(
                    HOSTS, {"action": "open", "url": "http://fixtures.test/account"}
                )
                assert account["text"] == "Welcome back", account.get("error")
                print("profile reopened, login retained")
                await containers.docker("kill", reopened.name)
                await reopened.stop()
                frame = await reopened.execute(
                    HOSTS, {"action": "screenshot", "owner": True}
                )
                assert frame["image"]
                print("profile reopened after container kill")
            finally:
                await reopened.stop()


if __name__ == "__main__":
    asyncio.run(main())
