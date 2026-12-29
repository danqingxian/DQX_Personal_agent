#!/usr/bin/env python3
"""Kill a real HTTP server and compare the reconnected SSE client with SQLite."""

import argparse
import asyncio
import hashlib
import json
import logging
import multiprocessing as mp
import os
import signal
import socket
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing, suppress
from multiprocessing.connection import wait
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import httpx

HOST = socket.gethostbyname("localhost")
SESSION = "/api/sessions/check"
SUBMIT = SESSION + "/threads/main/turns"
POINTS = (
    "submit.committed",
    "run.started",
    "model.streaming",
    "model.done",
    "reply.committed",
)
DISCONNECT = (httpx.ReadError, httpx.RemoteProtocolError)


async def fake_model(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    headers = await reader.readuntil(b"\r\n\r\n")
    length = headers.lower().split(b"content-length: ")[1].splitlines()[0]
    await reader.readexactly(int(length))
    events = [
        {"type": "message_start", "message": {"usage": {}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "ok"},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ]
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
    )
    for event in events:
        writer.write(f"data: {json.dumps(event)}\n\n".encode())
    writer.close()
    await writer.wait_closed()


def child(sock: socket.socket, directory: str, model: str, point: str) -> None:
    os.environ.update(
        DQX_HOST=HOST,
        DQX_PORT="0",
        DQX_DATA_DIR=directory,
        DQX_MODEL="fake",
        DQX_MODEL_BASE_URL=model,
        DQX_MODEL_API_KEY="fake",
        DQX_CRASH_AT=point,
        DQX_TOKEN_SHA256=hashlib.sha256(b"local").hexdigest(),
    )
    os.environ.pop("DQX_WEB_DIR", None)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from dqx.app.main import serve

    class TrialClock:
        def now(self) -> float:
            # Only the restarted worker sees the previous worker's lease expire.
            return 100.0 if point else 131.0

    logging.disable(logging.INFO)
    asyncio.run(serve([sock], TrialClock()))


@asynccontextmanager
async def server(
    directory: str, model: str, point: str
) -> AsyncIterator[httpx.AsyncClient]:
    with socket.create_server((HOST, 0)) as sock:
        port = sock.getsockname()[1]
        process = mp.get_context("forkserver").Process(
            target=child, args=(sock, directory, model, point)
        )
        process.start()
    try:
        async with httpx.AsyncClient(
            base_url=f"http://{HOST}:{port}",
            headers={"Authorization": "Bearer local"},
            trust_env=False,
            timeout=10,
        ) as client:
            yield client
        if point:
            await asyncio.to_thread(wait, [process.sentinel], 5)
            process.join(0)
            assert process.exitcode == -signal.SIGKILL, (point, process.exitcode)
    finally:
        if process.is_alive():
            process.kill()
        await asyncio.to_thread(wait, [process.sentinel])
        process.join(0)
        process.close()


async def receive(
    response: httpx.Response, seen: list[dict[str, Any]], *, initial: bool = False
) -> None:
    response.raise_for_status()
    cursor = None
    async for line in response.aiter_lines():
        if line.startswith("id: "):
            cursor = int(line[4:])
        if line.startswith("data: ") and cursor is not None:
            event = json.loads(line[6:])
            assert event["id"] == cursor and (not seen or cursor > seen[-1]["id"])
            seen.append(event)
            cursor = None
            if initial or event["type"] in {"turn.succeeded", "turn.failed"}:
                return


def verify(directory: str, seen: list[dict[str, Any]], turn: str) -> None:
    with closing(
        sqlite3.connect(f"file:{directory}/dqx.sqlite?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM events WHERE session='check' ORDER BY id")
        assert seen == [dict(row) | {"data": json.loads(row["data"])} for row in rows]
    assert {e["turn"] for e in seen} == {turn}
    assert [
        e["type"] for e in seen if e["type"] not in {"turn.started", "model.called"}
    ] == [
        "turn.queued",
        "message.committed",
        "message.committed",
        "turn.succeeded",
    ]
    assert seen[-2]["data"] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
    }


async def trial(point: str, model: str) -> None:
    body = {"request_id": str(uuid4()), "input": "hello"}
    seen: list[dict[str, Any]] = []
    with TemporaryDirectory() as directory:
        async with (
            server(directory, model, point) as client,
            client.stream("GET", SESSION + "/events") as stream,
        ):
            with suppress(*DISCONNECT):
                (await client.post(SUBMIT, json=body)).raise_for_status()
            with suppress(*DISCONNECT):
                await receive(stream, seen, initial=True)
        async with server(directory, model, "") as client:
            retry = await client.post(SUBMIT, json=body)
            assert retry.status_code == 200
            cursor = str(seen[-1]["id"] if seen else 0)
            async with client.stream(
                "GET",
                SESSION + "/events?after=0",
                headers={"Last-Event-ID": cursor},
            ) as stream:
                await receive(stream, seen)
            await asyncio.to_thread(verify, directory, seen, retry.json()["turn"]["id"])


async def main(point: str, runs: int) -> None:
    mp.set_forkserver_preload(["uvicorn", "httpx", "starlette.applications"])
    async with await asyncio.start_server(fake_model, HOST, 0) as model:
        url = f"http://{HOST}:{model.sockets[0].getsockname()[1]}"
        for i in range(0, runs, 4):
            await asyncio.gather(*(trial(point, url) for _ in range(min(4, runs - i))))
    print(
        f"{point}: {runs}/{runs} SIGKILL, SUCCEEDED, one turn, one reply, one terminal, SSE == store"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    tools = (
        "tool.started",
        "tool.recorded",
        "tool.applied",
        "tool.executing",
        "turn.waiting",
        "answer.committed",
        "lease.renewed",
    )
    scenarios = ("safe", "never", "approval", "steer", "cancel")
    parser.add_argument("--scenario", choices=(*scenarios, "all"))
    parser.add_argument("--point", choices=(*POINTS, *tools))
    parser.add_argument("--runs", required=True, type=int)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    if args.scenario:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from evals.tool_crash import matrix

        asyncio.run(
            matrix(
                list(scenarios) if args.scenario == "all" else [args.scenario],
                [args.point] if args.point else [*POINTS, *tools],
                args.runs,
            )
        )
    elif args.point in POINTS:
        asyncio.run(main(args.point, args.runs))
    else:
        parser.error("choose an HTTP crash point or specify --scenario")
