"""Crash the runtime with a real workspace and an SMTP receiver outside the victim."""

import asyncio
import multiprocessing as mp
import os
import signal
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from multiprocessing.connection import wait
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from dqx.hands.mail import SMTP
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime import runtime as kernel
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Executor, Message
from evals.clock import Clock
from tests.smtp import Sink

HOST = socket.gethostbyname("localhost")
MAIL = {"to": "inbox@localhost", "subject": "trial", "body": "one"}
FILE = {"path": "note", "content": "saved"}
TERMINALS = {"turn.succeeded", "turn.failed", "turn.cancelled"}


class Script:
    model = "script"

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.final = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        if os.getenv("DQX_CRASH_AT") == "lease.renewed":
            await asyncio.Event().wait()
        yield "draft"
        if len(messages) == 1:
            calls = []
            if self.scenario == "safe":
                calls.append(
                    {
                        "type": "tool_use",
                        "id": "file",
                        "name": "write_file",
                        "input": FILE,
                    }
                )
            if self.scenario == "approval":
                calls.append(
                    {
                        "type": "tool_use",
                        "id": "denied",
                        "name": "send_email",
                        "input": MAIL | {"subject": "deny"},
                    }
                )
            calls.append(
                {"type": "tool_use", "id": "mail", "name": "send_email", "input": MAIL}
            )
            yield Reply(calls, "tool_use", {})
            return
        question = messages[-1]["content"][-1].get("text") == "ready?"
        if not question:
            self.final.set()
            if self.scenario == "cancel":
                await self.release.wait()
        yield Reply(
            [{"type": "text", "text": "ready" if question else "sent"}], "end_turn", {}
        )


async def owner(runtime: Runtime, scenario: str, delivered: Callable[[], bool]) -> None:
    """Replay the owner's commands from the same cursor after a disconnect."""
    steered = False
    cards = {}
    async with aclosing(runtime.subscribe("s", 0)) as events:
        async for event in events:
            if not isinstance(event, Event):
                continue
            if event.type in TERMINALS:
                return
            if event.type == "interaction.requested":
                cards[event.data["id"]] = event.data
            if event.type != "turn.waiting":
                continue
            if scenario == "steer" and not steered:
                await runtime.submit("s", "t", "question", "ready?")
                steered = True
                continue
            key = event.data["interaction"]
            card = cards[key]
            if card["kind"] == "reconcile":
                choice = "happened" if delivered() else "did_not_happen"
            else:
                choice = (
                    "deny"
                    if card["prompt"]["arguments"]["subject"] == "deny"
                    else "approve"
                )
            await runtime.respond(key, key, {"decision": choice})


async def drive(
    root: Path,
    now: float,
    scenario: str,
    executor: Executor,
    delivered: Callable[[], bool],
    model: Script,
) -> list[Event]:
    async with (
        asyncio.timeout(12),
        SQLiteStore(root, Clock(now)) as store,
        Runtime(store, ChatAgent(model), executor, Policy()) as runtime,
    ):
        turn, _ = await runtime.submit("s", "t", "request", "send one")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(owner(runtime, scenario, delivered))
            if scenario == "cancel":
                await model.final.wait()
                await runtime.cancel(turn.id, "cancel")
                model.release.set()
        events = await store.events_after("s", 0)
    assert {e.turn for e in events} == {turn.id}
    assert [e.type for e in events if e.type in TERMINALS] == [
        "turn.cancelled" if scenario == "cancel" else "turn.succeeded"
    ]
    return events


async def exercise(
    root: Path, port: int, scenario: str, inbox: list[str], now: float
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    ) as client:
        tools = Tools(client, root / "files", SMTP(HOST, port, "sender@localhost"))
        events = await drive(
            root, now, scenario, tools, lambda: bool(inbox), Script(scenario)
        )
    calls = {
        e.data["call_id"]: e.data["execution_id"]
        for e in events
        if e.type == "tool.requested"
    }
    results = [e.data["execution_id"] for e in events if e.type == "tool.result"]
    messages = [e.data["content"] for e in events if e.type == "message.committed"]
    applied = [
        b["tool_use_id"] for msg in messages for b in msg if b["type"] == "tool_result"
    ]
    assert applied == list(calls) and sorted(results) == sorted(calls.values())
    assert inbox == [f"<{calls['mail']}@dqx.invalid>"]
    if scenario == "safe":
        assert await asyncio.to_thread((root / "files" / "note").read_text) == "saved"
    if scenario == "approval":
        assert len(calls) == 2 and any(e.data.get("state") == "DENIED" for e in events)
    if scenario == "steer":
        assert sum(b.get("text") == "ready" for msg in messages for b in msg) == 1


def kill_at(root: Path, port: int, scenario: str, point: str) -> None:
    os.environ["DQX_CRASH_AT"] = point
    if point == "lease.renewed":
        kernel._RENEW_EVERY = 0.01
    asyncio.run(exercise(root, port, scenario, [], 100))


async def trial(scenario: str, point: str) -> None:
    sink = Sink()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        async with await asyncio.start_server(sink.handle, HOST, 0) as server:
            port = server.sockets[0].getsockname()[1]
            worker = mp.get_context("forkserver").Process(
                target=kill_at, args=(root, port, scenario, point)
            )
            worker.start()
            try:
                # start() polls older children. Only the event loop may reap them,
                # otherwise two threads can consume the same forkserver status.
                await asyncio.to_thread(wait, [worker.sentinel], 16)
                worker.join(0)
                assert worker.exitcode == -signal.SIGKILL, (
                    scenario,
                    point,
                    worker.exitcode,
                )
            finally:
                if worker.is_alive():
                    worker.kill()
                    await asyncio.to_thread(wait, [worker.sentinel])
                    worker.join(0)
                worker.close()
            sent = point == "tool.applied" or (
                scenario != "safe" and point in {"tool.executing", "tool.recorded"}
            )
            assert len(sink.deliveries) == int(sent), (scenario, point, sink.deliveries)
            await exercise(root, port, scenario, sink.deliveries, 131)


async def matrix(scenarios: list[str], points: list[str], runs: int) -> None:
    mp.set_forkserver_preload(["evals.tool_crash"])
    for scenario in scenarios:
        for point in points:
            for i in range(0, runs, 6):
                await asyncio.gather(
                    *(trial(scenario, point) for _ in range(min(6, runs - i)))
                )
            print(
                scenario,
                point,
                runs,
                "SIGKILL, terminal, 1 delivery/turn, 0 duplicate results",
                flush=True,
            )
