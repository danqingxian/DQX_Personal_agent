"""Make two independent runtime processes race every lease on one SQLite file."""

import argparse
import asyncio
import multiprocessing as mp
from collections import Counter, defaultdict
from multiprocessing.synchronize import Barrier
from pathlib import Path
from tempfile import TemporaryDirectory

from dqx.app.main import SystemClock
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Run, Turn


async def compete(root: Path, total: int, reverse: bool, barrier: Barrier) -> None:
    lock, release = asyncio.Lock(), asyncio.Event()
    attempted: set[str] = set()
    finished: asyncio.Queue[str] = asyncio.Queue()

    class Rival(SQLiteStore):
        async def open_turns(self) -> list[Turn]:
            turns = await super().open_turns()
            if not attempted:
                assert len(turns) == total
                # Both readers must have seen every candidate before claiming.
                await asyncio.to_thread(barrier.wait)
                if reverse:
                    turns.reverse()
            return turns

        async def start_run(self, turn_id: str) -> Turn | None:
            async with lock:
                assert turn_id not in attempted
                turn = await super().start_run(turn_id)
                attempted.add(turn_id)
                # Starting from opposite ends exercises both writers even under skew.
                if len(attempted) in {1, total}:
                    await asyncio.to_thread(barrier.wait)
                if len(attempted) == total:
                    release.set()
                if turn is None:
                    finished.put_nowait(turn_id)
                return turn

    class Echo:
        async def run(self, run: Run) -> None:
            # The losing claim must see a live lease, never just a finished Turn.
            await release.wait()
            await run.reply([{"type": "text", "text": store.owner}])
            finished.put_nowait(run.turn.id)

    async with (
        asyncio.timeout(25),
        Rival(root, SystemClock()) as store,
        Runtime(store, Echo()),
    ):
        completed = {await finished.get() for _ in range(total)}
        assert completed == attempted and len(completed) == total


def worker(root: Path, total: int, reverse: bool, barrier: Barrier) -> None:
    asyncio.run(compete(root, total, reverse, barrier))


async def seed(root: Path, total: int) -> None:
    async with SQLiteStore(root, SystemClock()) as store:
        for i in range(total):
            await store.accept_turn("race", str(i), str(i), "echo")


async def verify(root: Path, total: int) -> None:
    grouped: dict[str, list[Event]] = defaultdict(list)
    async with SQLiteStore(root, SystemClock()) as store:
        for event in await store.events_after("race", 0):
            assert event.turn
            grouped[event.turn].append(event)
    assert len(grouped) == total
    wins: Counter[str] = Counter()
    for events in grouped.values():
        (start,) = [e.data for e in events if e.type == "turn.started"]
        (reply,) = [
            e.data
            for e in events
            if e.type == "message.committed" and e.data["role"] == "assistant"
        ]
        assert start["run"] == start["epoch"] == 1
        assert reply["content"][0]["text"] == start["owner"]
        assert [
            e.type
            for e in events
            if e.type in {"turn.succeeded", "turn.failed", "turn.cancelled"}
        ] == ["turn.succeeded"]
        wins[start["owner"]] += 1
    assert len(wins) == min(2, total)
    print(
        f"PASS workers=2 claims={2 * total} turns={total} wins={sorted(wins.values())} duplicate_starts=0 duplicate_replies=0"
    )


def main(total: int) -> None:
    context = mp.get_context("spawn")
    barrier = context.Barrier(2, timeout=10)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        asyncio.run(seed(root, total))
        workers = []
        try:
            for reverse in (False, True):
                process = context.Process(
                    target=worker, args=(root, total, reverse, barrier)
                )
                process.start()
                workers.append(process)
            for process in workers:
                process.join(35)
                assert process.exitcode == 0, (process.pid, process.exitcode)
        finally:
            for process in workers:
                if process.is_alive():
                    process.kill()
                    process.join(5)
                process.close()
        asyncio.run(verify(root, total))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Verification requires assertions enabled")
    parser = argparse.ArgumentParser()
    parser.add_argument("--turns", type=int, default=100)
    args = parser.parse_args()
    if args.turns < 1:
        parser.error("--turns must be positive")
    main(args.turns)
