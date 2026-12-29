"""Reopen the same pending approval after two process restarts."""

import asyncio
import sys
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from dqx.hands.mail import SMTP
from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event
from tests.smtp import Sink

from .clock import Clock
from .tool_crash import HOST, Script, exercise


async def wait(root: Path, port: int, elapsed: int) -> None:
    async with (
        asyncio.timeout(10),
        httpx.AsyncClient(trust_env=False) as http,
        SQLiteStore(root, Clock(100 + elapsed)) as store,
        Runtime(
            store,
            ChatAgent(Script("never")),
            Tools(http, root / "files", SMTP(HOST, port, "sender@localhost")),
            Policy(),
        ) as runtime,
        aclosing(runtime.subscribe("s", 0)) as events,
    ):
        await runtime.submit("s", "t", "request", "send one")
        async for event in events:
            if isinstance(event, Event) and event.type == "turn.waiting":
                break
        state = await runtime.snapshot("s")
        (card,) = state.interactions
        (turn,) = state.turns
        assert card["kind"] == "approval" and turn.runs == 1
        print(turn.id, card["id"])


async def main() -> None:
    with TemporaryDirectory() as folder:
        sink = Sink()
        async with await asyncio.start_server(sink.handle, HOST, 0) as server:
            port = server.sockets[0].getsockname()[1]
            keys = []
            for elapsed in (0, 300):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "evals.approval",
                    folder,
                    str(port),
                    str(elapsed),
                    stdout=asyncio.subprocess.PIPE,
                )
                stdout, _ = await process.communicate()
                assert process.returncode == 0 and stdout and not sink.deliveries
                keys.append(stdout)
                print(f"t+{elapsed}s WAITING, no sends")
            assert keys[0] == keys[1]
            await exercise(Path(folder), port, "never", sink.deliveries, 700)
            async with SQLiteStore(Path(folder), Clock(700)) as store:
                history = await store.events_after("s", 0)
            turn, card = keys[0].decode().split()
            assert {e.turn for e in history} == {turn}
            assert [
                e.data["id"] for e in history if e.type == "interaction.resolved"
            ] == [card]
            assert history[-1].at - history[0].at == 600
            print("t+600s approved, same interaction and Turn, SUCCEEDED, 1 delivery")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        asyncio.run(main())
    else:
        asyncio.run(wait(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])))
