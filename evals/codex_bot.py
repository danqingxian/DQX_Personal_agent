"""E5: a Codex bot end to end, with the scripted codex-acp in `tests/fake_acp.py` in place
of the real one, so it spends no Codex quota (COMPUTERS.md §3.6).

Everything else is real: DQX's store, bots, computers, gate and executor; the Mac program
paired over DQX's HTTP API; the link through the loopback relay from `dqx/link/server.py`;
send_email to a local SMTP sink. Eight cases:

  a. a message gets a reply, and the next one is answered in the same Codex session;
  b. with the Mac offline the turn waits on its signal, and answers once it is back;
  c. Codex calls send_email, an outward DQX tool, and the owner gets an approval card;
  d. codex-acp is killed while the card is open: the session resumes, the result goes in
     as a message, and the email is sent once;
  e. a steer while Codex waits on send_email is answered in the same DQX turn.

  f. cancellation reaches both an open tool and an active prompt on the Mac;
  g. an offline stop survives reconnect and a busy Mac;
  h. a cancellation can overtake the start before the Mac sees it.

    uv run python -m evals.codex_bot
"""

import asyncio
import hashlib
import json
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from computer.mac.codex import Setup
from computer.mac.program import Home, Program
from dqx.app.bots import Bots
from dqx.app.commands import setup
from dqx.app.computers import SESSION, Computers
from dqx.app.config import Link
from dqx.app.http import create_app
from dqx.app.main import Team
from dqx.hands.mail import SMTP
from dqx.hands.tools import Tools
from dqx.harness.codex import HELD, CodexAgent
from dqx.harness.executor import Registry
from dqx.harness.policy import RULES, Policy
from dqx.link.server import HOST, Relay
from dqx.link.tunnel import RemoteError
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Agent, Event
from tests.smtp import Sink
from tests.test_http import AUTH
from tests.test_link import FAST, running, until

FAKE = Path(__file__).resolve().parent.parent / "tests" / "fake_acp.py"
EMAIL = {"to": "owner@localhost", "subject": "周报", "body": "这周接上了 Codex bot。"}
RULES_ = [
    {"match": "不要再调一次", "do": [{"reply": "收到断开前那次调用的结果。"}]},
    {
        "match": "发周报",
        "do": [
            {"say": "我来发。"},
            {"call": "send_email", "arguments": EMAIL},
            {"reply": "发好了：{result}；插话：{steer}"},
        ],
    },
    {"match": "等我说停", "do": [{"until": "steer"}]},
    {"match": "", "do": [{"reply": "你说 {prompt}；之前 {earlier}"}]},
]


class Clock:
    def now(self) -> float:
        return time.time()


class Failed(Exception):
    pass


def expect(condition: bool, what: str, *seen: object) -> None:
    if not condition:
        raise Failed(" ".join([what, *map(repr, seen)]))


@dataclass
class World:
    folder: Path
    store: SQLiteStore
    runtime: Runtime
    computers: Computers
    client: httpx.AsyncClient
    sink: Sink
    home: Home
    setup: Setup
    device: str = ""

    def program(self) -> Program:
        return Program(
            self.home, lambda _: None, codex=self.setup, now=time.time, retry=FAST
        )

    def journal(self, kind: str) -> list[dict[str, Any]]:
        path = self.folder / "acp" / "journal.jsonl"
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        return [line for line in lines if line["kind"] == kind]

    async def next(self, kind: str, after: int) -> Event:
        async with aclosing(self.runtime.subscribe("s", after)) as stream:
            async for frame in stream:
                if isinstance(frame, Event) and frame.type == kind:
                    return frame
        raise Failed(f"The stream ended before {kind}")

    async def ask(self, request: str, text: str) -> tuple[str, int]:
        """Submit a message; the turn id and the id to watch its events after."""
        events = await self.store.events_after("s", 0)
        after = events[-1].id if events else 0
        turn, _ = await self.runtime.submit("s", "main", request, text)
        return turn.id, after

    async def ended(self, turn: str, after: int) -> Event:
        while True:
            event = await self.next("turn.succeeded", after)
            failed = [
                e
                for e in await self.store.events_after("s", after)
                if e.type == "turn.failed" and e.turn == turn
            ]
            if failed:
                raise Failed(f"Turn failed: {failed[0].data['error']}")
            if event.turn == turn:
                return event
            after = event.id

    async def replies(self, turn: str) -> list[str]:
        return [
            block["text"]
            for e in await self.store.events_after("s", 0)
            if e.turn == turn
            and e.type == "message.committed"
            and e.data["role"] == "assistant"
            for block in e.data["content"]
            if block["type"] == "text"
        ]

    async def approve(self, card: Event) -> None:
        await self.runtime.respond(
            card.data["id"], f"ok-{card.id}", {"decision": "approve"}
        )


@asynccontextmanager
async def world(folder: Path, relay: Relay) -> AsyncIterator[World]:
    sink = Sink()
    async with (
        await asyncio.start_server(sink.handle, HOST, 0) as server,
        SQLiteStore(folder / "dqx", Clock()) as store,
        httpx.AsyncClient(trust_env=False) as http,
    ):
        port = server.sockets[0].getsockname()[1]
        await setup(store)
        bots = Bots(store, "iris")
        await bots.setup("script", ["recall", "remember"])
        tools = Tools(http, folder / "workspace", SMTP(HOST, port, "dqx@localhost"))
        installed = Registry(tools)
        computers = Computers(
            store,
            Link(relay.url, relay.url, folder / "link.json"),
            frozenset({*installed.providers, *RULES}),
            retry=FAST,
        )

        def build(queued: dict[str, Any]) -> tuple[Agent, Registry]:
            # As dqx/app/main.py builds a Codex bot, over the tools this eval installs.
            bot, device = queued["bot"], queued["computer"]["id"]
            offered = [d for d in installed.definitions if d["name"] in bot["tools"]]
            return CodexAgent(
                computers.mac(device),
                device,
                bot,
                offered,
                clock=store.clock,
                revoked=computers.revoked,
            ), installed

        team = Team(store, build)
        runtime = Runtime(store, team, team, Policy(frozenset(installed.providers)))
        await computers.setup(runtime)
        app = create_app(
            runtime,
            hashlib.sha256(b"test-only").hexdigest(),
            bots=bots,
            computers=computers,
        )
        home = Home(folder / "mac")
        home.prepare()
        codex = Setup((sys.executable, str(FAKE)), folder / "c.sock", folder / "DQX")
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://eval",
                headers=AUTH,
            ) as client,
            running(computers.run()),
            runtime,
        ):
            yield World(folder, store, runtime, computers, client, sink, home, codex)


async def pair(w: World) -> None:
    reply = await w.client.post("/api/computers/pairing", json={"request_id": "pair"})
    reply.raise_for_status()
    await w.program().pair(reply.json()["uri"])
    [paired] = [
        e.data
        for e in await w.store.events_after(SESSION, 0)
        if e.type == "computer.paired"
    ]
    w.device = paired["id"]
    change = {"harness": "codex", "computer": w.device, "tools": ["send_email"]}
    body = {"request_id": "codex", "bot": change}
    (await w.client.patch("/api/bots/iris", json=body)).raise_for_status()


async def case_a(w: World) -> str:
    first, after = await w.ask("a1", "你好")
    await w.ended(first, after)
    second, after = await w.ask("a2", "还记得吗")
    await w.ended(second, after)
    expect(await w.replies(first) == ["你说 你好；之前"], "a: first reply")
    expect(await w.replies(second) == ["你说 还记得吗；之前 你好"], "a: same session")
    expect(len(w.journal("new")) == 1, "a: one Codex session")
    return "a reply per message, one pinned Codex session"


async def case_b(w: World, mac: asyncio.Task[None]) -> tuple[asyncio.Task[None], str]:
    mac.cancel()
    await asyncio.gather(mac, return_exceptions=True)
    await until(lambda: not w.computers.online(w.device))
    turn, after = await w.ask("b", "在吗")
    waiting = await w.next("turn.waiting", after)
    expect(waiting.data["kind"] == "signal", "b: waits on a signal")
    expect(waiting.data["on"] == f"computer:{w.device}", "b: on the Mac's signal")
    started = time.perf_counter()
    mac = asyncio.create_task(w.program().run())
    await w.ended(turn, waiting.id)
    seconds = time.perf_counter() - started
    asked = [p for p in w.journal("prompt") if p["text"] == "在吗"]
    expect(len(asked) == 1, "b: asked Codex once")
    expect(len(w.journal("resume")) == 1, "b: resumed the session")
    return (
        mac,
        f"waited on computer:<id>, answered {seconds:.2f}s after the Mac came back",
    )


async def case_c_d(w: World) -> str:
    turn, after = await w.ask("cd", "发周报")
    card = await w.next("interaction.requested", after)
    expect(card.data["prompt"]["name"] == "send_email", "c: card for send_email")
    expect(w.sink.deliveries == [], "c: nothing sent before approval")
    starts = len(w.journal("start"))
    os.killpg(w.journal("start")[-1]["pgid"], signal.SIGKILL)
    await w.approve(card)
    await w.ended(turn, card.id)
    expect(len(w.sink.deliveries) == 1, "d: sent once")
    expect(len(w.journal("start")) == starts + 1, "d: a new adapter")
    expect(len(w.journal("resume")) == 2, "d: the session resumed")
    told = w.journal("prompt")[-1]["text"]
    expect("send_email" in told and "不要再调一次" in told, "d: result as a message")
    expect(len(w.journal("mcp_call")) == 1, "d: Codex called once")
    expect(
        await w.replies(turn) == ["我来发。", "收到断开前那次调用的结果。"], "d: reply"
    )
    return (
        "card before sending; after the kill: resumed, result as a message, sent once"
    )


async def case_e(w: World) -> str:
    turn, after = await w.ask("e", "再发周报")
    card = await w.next("interaction.requested", after)
    await w.runtime.steer(turn, "steer", "抄送我自己")
    held = await w.next("message.committed", card.id)
    while held.data["role"] != "assistant":
        held = await w.next("message.committed", held.id)
    await w.approve(card)
    await w.ended(turn, held.id)
    replies = await w.replies(turn)
    expect(replies[1] == HELD, "e: the steer is acknowledged", replies)
    expect(replies[-1].endswith("插话：抄送我自己"), "e: Codex got the steer")
    expect(len(w.journal("steer")) == 1, "e: delivered as steering")
    expect(len(w.sink.deliveries) == 2, "e: sent once more")
    turns = [e for e in await w.store.events_after("s", 0) if e.turn == turn]
    expect(sum(e.type == "turn.succeeded" for e in turns) == 1, "e: one DQX turn")
    return "acknowledged at once, steered into the running prompt, same turn"


async def case_cancel(w: World) -> str:
    """Stop both a held tool and a running prompt, without waiting 30s for work.start."""
    sent = len(w.sink.deliveries)
    cancellations = len(w.journal("cancel"))
    turn, after = await w.ask("cancel-card", "发周报")
    await w.next("turn.waiting", after)
    await w.runtime.cancel(turn, "no")
    await until(lambda: len(w.journal("cancel")) == cancellations + 1)
    expect(len(w.sink.deliveries) == sent, "cancel: no new delivery")
    prompts = len(w.journal("prompt"))
    turn, after = await w.ask("cancel-prompt", "等我说停")
    await until(lambda: len(w.journal("prompt")) > prompts)
    await w.runtime.cancel(turn, "stop")
    await until(lambda: len(w.journal("cancel")) == cancellations + 2)
    await w.next("turn.cancelled", after)
    return "stopped the held tool and the running Mac prompt, no delivery"


async def case_offline_cancel(w: World, relay: Relay) -> str:
    sent = len(w.sink.deliveries)
    cancellations = len(w.journal("cancel"))
    call = w.computers.call
    attempts: list[str] = []

    async def busy_once(
        device: str, method: str, params: dict[str, Any], bound: float
    ) -> dict[str, Any]:
        if method == "work.cancel":
            attempts.append(params["id"])
            if len(attempts) == 1:
                raise RemoteError("RATE_LIMITED", "Too many calls at once")
        return await call(device, method, params, bound)

    turn, after = await w.ask("cancel-offline", "发周报")
    card = await w.next("interaction.requested", after)
    with patch.object(w.computers, "call", busy_once):
        await relay.stop()
        try:
            await until(lambda: not w.computers.online(w.device))
            await w.runtime.cancel(turn, "stop-offline")
            await w.next("turn.cancelled", card.id)
            expect(len(w.journal("cancel")) == cancellations, "g: disconnected")
        finally:
            await relay.start()
        await until(lambda: len(w.journal("cancel")) == cancellations + 1)
    expect(
        len(attempts) == 2 and attempts[0] == attempts[1], "g: wrong retry", attempts
    )
    expect(len(w.sink.deliveries) == sent, "g: no delivery after reconnect")
    return "cancelled offline, retried after busy Mac, held tool stopped, no delivery"


async def case_cancel_before_start(w: World) -> str:
    """Hold a dispatched start at the sender until the Mac answers the stop."""
    sent, cancelled = asyncio.Event(), asyncio.Event()
    call = w.computers.call
    prompts = len(w.journal("prompt"))
    states: list[str] = []

    async def reorder(
        device: str, method: str, params: dict[str, Any], bound: float
    ) -> dict[str, Any]:
        if method == "work.start":
            sent.set()
            await cancelled.wait()
        result = await call(device, method, params, bound)
        if method in {"work.cancel", "work.start"}:
            states.append(result["state"])
        if method == "work.cancel":
            cancelled.set()
        return result

    with patch.object(w.computers, "call", reorder):
        turn, after = await w.ask("late-start", "你好")
        await sent.wait()
        await w.runtime.cancel(turn, "earlier-stop")
        await w.next("turn.cancelled", after)
        await until(lambda: len(states) >= 2)
    expect(states == ["stopped", "stopped"], "h: late start", states)
    expect(len(w.journal("prompt")) == prompts, "h: cancelled work ran")
    return "stop won before dispatch arrived, no new prompt"


async def main() -> None:
    folder = Path(tempfile.mkdtemp(prefix="e5", dir="/tmp"))
    script = folder / "script.json"
    script.write_text(json.dumps({"pins": {}, "rules": RULES_}))
    os.environ["FAKE_ACP_SCRIPT"] = str(script)
    os.environ["FAKE_ACP_STATE"] = str(folder / "acp")
    relay = Relay()
    await relay.start()
    results: list[tuple[str, str]] = []
    try:
        async with asyncio.timeout(60), world(folder, relay) as w:
            await pair(w)
            mac = asyncio.create_task(w.program().run())
            try:
                await until(lambda: w.computers.online(w.device))
                results.append(("a", await case_a(w)))
                mac, said = await case_b(w, mac)
                results.append(("b", said))
                said = await case_c_d(w)
                results += [("c", "send_email waited for the owner"), ("d", said)]
                results.append(("e", await case_e(w)))
                results.append(("f", await case_cancel(w)))
                results.append(("g", await case_offline_cancel(w, relay)))
                results.append(("h", await case_cancel_before_start(w)))
            finally:
                mac.cancel()
                await asyncio.gather(mac, return_exceptions=True)
    finally:
        await relay.stop()
        shutil.rmtree(folder)
    for case, said in results:
        print(f"E5 {case}: pass, {said}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except* Failed as failures:
        print(f"E5 failed: {failures.exceptions[0]}")
        sys.exit(1)
