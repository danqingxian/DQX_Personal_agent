"""Drive a fresh DQX session over HTTP and capture its wire data for replay."""

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

SESSION = "/api/sessions/main"
SNAPSHOT = SESSION + "/snapshot"
DISCONNECT = (httpx.NetworkError, httpx.RemoteProtocolError)
TERMINAL = {"turn.succeeded", "turn.failed", "turn.cancelled"}
type Data = dict[str, Any]


@dataclass(frozen=True)
class Scenario:
    prompt: str
    send: str | None = None
    crash_at: str | None = None
    bots: tuple[str, ...] = ()


SCENARIOS = {
    "chat": Scenario("Hello, DQX!"),
    "long": Scenario("长"),
    "tools": Scenario("工具"),
    "approval": Scenario("审批", "approve"),
    "denial": Scenario("审批", "deny"),
    "fail": Scenario("失败"),
    "restart": Scenario("Welcome back, DQX!", crash_at="model.streaming"),
    "team": Scenario(
        "周五下午想约周老师聊合作，帮我准备一下。",
        "approve",
        bots=("calendar", "research", "mail"),
    ),
    # The third MCP call is the send, after search and read.
    "unknown": Scenario("审批", "approve", "tool.executing:3"),
}


def _decision(scenario: Scenario, card: Data) -> str:
    match card["kind"], card["prompt"]["name"]:
        case "approval", "mail_search" | "mail_read":
            # Search results are external context, so even reading can require approval.
            return "approve"
        case "approval", "mail_send" if scenario.send:
            return scenario.send
        case "reconcile", "mail_send":
            return "happened"
    raise ValueError("Unexpected interaction")


class _Recorder:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.start = time.monotonic()
        self.frames: list[Data] = []
        self.commands: list[Data] = []

    def elapsed(self) -> int:
        return round((time.monotonic() - self.start) * 1000)

    async def snapshot(self) -> Data:
        return (await self.client.get(SNAPSHOT)).raise_for_status().json()

    async def post(self, path: str, **fields: object) -> Data:
        body = {"request_id": str(uuid4()), **fields}
        stamp = self.elapsed()
        # A process death can lose the receipt for an already committed command.
        while True:
            try:
                response = await self.client.post(path, json=body)
                break
            except DISCONNECT:
                await asyncio.sleep(0.05)
        response.raise_for_status()
        receipt = response.json()
        self.commands.append(
            {
                "t_ms": stamp,
                "method": "POST",
                "path": path,
                "body": body,
                "status": response.status_code,
                "response": receipt,
            }
        )
        return receipt

    async def events(self, cursor: int, prompt: str) -> AsyncGenerator[Data]:
        turn = None
        headers = {"Accept": "text/event-stream"}
        url = f"{SESSION}/events?after={cursor}"
        while True:
            try:
                async with self.client.stream("GET", url, headers=headers) as stream:
                    stream.raise_for_status()
                    if turn is None:
                        receipt = await self.post(
                            SESSION + "/threads/main/turns", input=prompt
                        )
                        turn = receipt["turn"]["id"]
                    kind = ""
                    async for line in stream.aiter_lines():
                        if line.startswith("event: "):
                            kind = line[7:]
                        if not line.startswith("data: ") or kind not in {
                            "event",
                            "delta",
                        }:
                            continue
                        data = json.loads(line[6:])
                        self.frames.append(
                            {"t_ms": self.elapsed(), "kind": kind, "data": data}
                        )
                        if kind == "event":
                            cursor = data["id"]
                            if data["turn"] == turn:
                                yield data
            except DISCONNECT:
                # The same reconnect path handles an orderly EOF and a killed process.
                pass
            headers["Last-Event-ID"] = str(cursor)
            url = SESSION + "/events"
            await asyncio.sleep(0.05)


async def capture(client: httpx.AsyncClient, name: str) -> Data:
    """Record a single Turn, reconnecting only from durable event cursors."""
    scenario = SCENARIOS[name]
    recorder = _Recorder(client)
    for bot in scenario.bots:
        # Workers answer in text: their tools are not what this recording is about.
        definition = {
            "name": bot,
            "persona": "Answer in one sentence.",
            "model": "fake",
            "tools": [],
            "memory": bot,
            "hosts": [],
        }
        body = {"request_id": str(uuid4()), "bot": definition}
        (await client.post("/api/bots", json=body)).raise_for_status()
    initial = await recorder.snapshot()
    checkpoints: list[Data] = []
    cards: dict[str, Data] = {}
    async with aclosing(recorder.events(initial["cursor"], scenario.prompt)) as events:
        async for event in events:
            details = event["data"]
            if event["type"] == "interaction.requested":
                cards[details["id"]] = details
            elif event["type"] == "turn.waiting":
                checkpoints.append(await recorder.snapshot())
                key = details["interaction"]
                if cards[key]["kind"] == "delegation":
                    continue
                decision = _decision(scenario, cards.pop(key))
                await recorder.post(
                    f"/api/interactions/{key}/respond", answer={"decision": decision}
                )
            elif event["type"] in TERMINAL:
                break

    final = await recorder.snapshot()
    return {
        "scenario": name,
        "snapshot_start": initial,
        "frames": recorder.frames,
        "commands": recorder.commands,
        "checkpoints": checkpoints,
        "snapshot_end": final,
    }


if __name__ == "__main__":
    # Only the replacement child in a disposable recording sees the expired
    # 30-second lease. Interactive development always uses the system clock.
    from dqx.app.main import SystemClock, serve

    class RecoveryClock(SystemClock):
        def now(self) -> float:
            return super().now() + 31

    asyncio.run(serve(clock=RecoveryClock()))
