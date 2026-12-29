"""E5 against the real codex-acp: the Codex bot end to end, three short prompts.

The world is `evals/codex_bot.py`'s: DQX, the loopback relay, the Mac program paired
over HTTP, send_email to a local SMTP sink. Only the adapter is real, so this spends the
owner's Codex quota (about three low-effort prompts) and needs codex-acp installed and
logged in. Run it before trusting a new codex-acp version (COMPUTERS.md §3.7):

  1. a reply, with no tool;
  2. send_email waits for the owner's card; codex-acp is killed while it waits; after the
     approval the session resumes in a new adapter and the email goes out once;
  3. the persona is still there after the resume.

The Codex session it opened is deleted from the owner's Codex history at the end.

    DQX_CODEX_ACP=$(which codex-acp) uv run python -m evals.codex_real
"""

import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from computer.mac.codex import Setup
from dqx.link.server import Relay
from evals.codex_bot import Failed, expect, pair, world
from tests.test_link import until

NONCE = "NONCE-51c2"
PERSONA = f"你是 iris，主人的助手。暗号是 {NONCE}。只在被问到暗号时说出它。用中文回答。"


def adapters(command: str) -> list[int]:
    """The process ids running this codex-acp."""
    # pgrep exits 1 when nothing matches.
    found = subprocess.run(
        ["pgrep", "-f", command], check=False, capture_output=True, text=True
    )
    return [int(pid) for pid in found.stdout.split()]


def codex(command: str) -> str:
    """What to look for to find the Codex that this codex-acp bundles: its package
    folder, which also holds codex-acp's own files."""
    real = Path(command).resolve()
    roots = [p for p in real.parents if p.name == "node_modules"]
    return str(roots[0] / "@openai") if roots else command


async def left(command: str) -> list[int]:
    """What still runs after the program stopped. Codex runs in a process group of its
    own and ends a moment after its adapter, once its stdin closes."""
    running = adapters(command) + adapters(codex(command))
    for _ in range(20):
        if not running:
            break
        await asyncio.sleep(0.5)
        running = adapters(command) + adapters(codex(command))
    return running


async def delete(command: str, sessions: list[str]) -> None:
    """Remove the sessions from the owner's Codex history."""
    process = await asyncio.create_subprocess_exec(
        command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        limit=16 * 1024 * 1024,
    )
    assert process.stdin is not None and process.stdout is not None
    requests = [("initialize", {"protocolVersion": 1, "clientCapabilities": {}})]
    requests += [("session/delete", {"sessionId": id}) for id in sessions]
    try:
        for number, (method, params) in enumerate(requests, 1):
            line = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
            process.stdin.write(json.dumps(line).encode() + b"\n")
            await process.stdin.drain()
            while True:
                answer = json.loads(
                    await asyncio.wait_for(process.stdout.readline(), 60)
                )
                if answer.get("id") == number:
                    break
            if method == "session/delete":
                print(f"deleted {params['sessionId']}: {'error' not in answer}")
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        await process.wait()


async def main() -> None:
    command = os.environ.get("DQX_CODEX_ACP") or shutil.which("codex-acp")
    if not command:
        sys.exit("Set DQX_CODEX_ACP to codex-acp, or put it on PATH.")
    folder = Path(tempfile.mkdtemp(prefix="e5r", dir="/tmp"))
    relay = Relay()
    await relay.start()
    started = time.time()
    sessions: list[str] = []
    try:
        async with asyncio.timeout(600), world(folder, relay) as w:
            w.setup = Setup((command,), folder / "c.sock", folder / "DQX")
            await pair(w)
            body = {"request_id": "persona", "bot": {"persona": PERSONA}}
            (await w.client.patch("/api/bots/iris", json=body)).raise_for_status()
            mac = asyncio.create_task(w.program().run())
            try:
                await until(lambda: w.computers.online(w.device))

                turn, after = await w.ask(
                    "r1", "你好，用一句话说你是谁，不要调用任何工具。"
                )
                await w.ended(turn, after)
                said = await w.replies(turn)
                expect(bool(said) and bool(said[-1].strip()), "1: a reply", said)
                print(f"1 at {time.time() - started:.0f}s: {said[-1]}")

                turn, after = await w.ask(
                    "r2",
                    "用 send_email 给 owner@localhost 发一封邮件，主题 smoke，正文 hello。"
                    "只调用一次，发完用一句话告诉我。",
                )
                card = await w.next("interaction.requested", after)
                expect(
                    card.data["prompt"]["name"] == "send_email", "2: a send_email card"
                )
                expect(w.sink.deliveries == [], "2: nothing sent before approval")
                groups = {os.getpgid(pid) for pid in adapters(command)}
                expect(bool(groups), "2: an adapter runs")
                for group in groups:
                    os.killpg(group, signal.SIGKILL)
                await w.approve(card)
                await w.ended(turn, card.id)
                expect(len(w.sink.deliveries) == 1, "2: sent once", w.sink.deliveries)
                print(
                    f"2 at {time.time() - started:.0f}s: {(await w.replies(turn))[-1]}"
                )

                turn, after = await w.ask("r3", "暗号是什么？只回暗号。")
                await w.ended(turn, after)
                said = await w.replies(turn)
                expect(any(NONCE in text for text in said), "3: the persona", said)
                expect(len(w.sink.deliveries) == 1, "3: still sent once")
                print(f"3 at {time.time() - started:.0f}s: {said[-1]}")
            finally:
                mac.cancel()
                await asyncio.gather(mac, return_exceptions=True)
                with sqlite3.connect(folder / "mac" / "log.sqlite") as db:
                    rows = db.execute("SELECT session FROM codex_threads")
                    sessions = [row[0] for row in rows]
    finally:
        await relay.stop()
        if sessions:
            await delete(command, sessions)
        shutil.rmtree(folder)
    running = await left(command)
    expect(not running, "no codex-acp or Codex left running", running)
    print("E5 with the real codex-acp: pass")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except* Failed as failures:
        print(f"E5 with the real codex-acp failed: {failures.exceptions[0]}")
        sys.exit(1)
