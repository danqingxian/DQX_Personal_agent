import asyncio
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from computer.mac.log import MOVES, IllegalMove, Log


class Wall:
    def __init__(self) -> None:
        self.time = 1000.0

    def __call__(self) -> float:
        self.time += 1
        return self.time


@pytest.fixture
async def log(tmp_path: Path) -> AsyncIterator[Log]:
    log = Log(tmp_path / "log.sqlite", Wall())
    await log.open()
    yield log
    await log.close()


LEGAL = [(state, to) for state, targets in MOVES.items() for to in targets]
ILLEGAL = [
    (state, to)
    for state in MOVES
    for to in MOVES
    if to not in MOVES[state] and to != state
]


async def at(log: Log, id: str, state: str) -> None:
    """Put a row in `state` along legal moves."""
    await log.add(id, "tool", "d", "工具 noop")
    path = {
        "running": [],
        "done": ["done"],
        "stopped": ["stopped"],
        "lost": ["lost"],
    }[state]
    for step in path:
        await log.move(id, step, {"content": "ok"} if step == "done" else None)


def test_the_table_is_the_contracts() -> None:
    assert MOVES == {
        "running": {"done", "stopped", "lost"},
        "lost": {"running"},
        "done": set(),
        "stopped": set(),
    }


@pytest.mark.parametrize("state,to", LEGAL)
async def test_every_legal_move(log: Log, state: str, to: str) -> None:
    async with asyncio.timeout(5):
        await at(log, "w", state)
        moved = await log.move("w", to, {"content": "ok"})
        assert moved.state == to
        assert moved.result == ({"content": "ok"} if to == "done" else None)
        assert (moved.ended_at is None) == (to == "running")


@pytest.mark.parametrize("state,to", ILLEGAL)
async def test_illegal_moves_raise(log: Log, state: str, to: str) -> None:
    async with asyncio.timeout(5):
        await at(log, "w", state)
        with pytest.raises(IllegalMove):
            await log.move("w", to)
        work = await log.get("w")
        assert work is not None and work.state == state


async def test_a_missing_row_cannot_move(log: Log) -> None:
    async with asyncio.timeout(5):
        with pytest.raises(IllegalMove):
            await log.move("nobody", "done")


async def test_the_first_add_wins(log: Log) -> None:
    async with asyncio.timeout(5):
        first, created = await log.add("w", "tool", "one", "工具 noop")
        again, repeated = await log.add("w", "tool", "two", "工具 slow")
        assert created and not repeated
        assert first == again and again.digest == "one" and again.state == "running"


async def test_racing_adds_create_one_row(log: Log) -> None:
    async with asyncio.timeout(5):
        outcomes = await asyncio.gather(
            *(log.add("w", "tool", f"d{n}", "工具 noop") for n in range(20))
        )
        assert sum(created for _, created in outcomes) == 1
        assert len({work.digest for work, _ in outcomes}) == 1


async def test_opening_marks_running_rows_lost_and_keeps_the_rest(
    tmp_path: Path,
) -> None:
    async with asyncio.timeout(5):
        path = tmp_path / "log.sqlite"
        log = Log(path, Wall())
        await log.open()
        for id, state in (
            ("a", "running"),
            ("b", "done"),
            ("c", "stopped"),
            ("d", "lost"),
        ):
            await at(log, id, state)
        await log.close()
        again = Log(path, Wall())
        assert await again.open() == ["a"]
        states = {id: (await again.get(id)) for id in "abcd"}
        assert {id: work.state for id, work in states.items() if work} == {
            "a": "lost",
            "b": "done",
            "c": "stopped",
            "d": "lost",
        }
        assert states["b"] is not None and states["b"].result == {"content": "ok"}
        await again.close()


async def test_the_file_is_the_owners(tmp_path: Path) -> None:
    async with asyncio.timeout(5):
        path = tmp_path / "log.sqlite"
        log = Log(path, Wall())
        await log.open()
        await log.close()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
