import asyncio
from pathlib import Path

import pytest

from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import RequestIdConflict, TurnStatus, transition


class Clock:
    def now(self) -> float:
        return 123.0


def test_turn_transitions() -> None:
    s = TurnStatus
    assert transition(s.QUEUED, s.RUNNING) == s.RUNNING
    assert transition(s.WAITING, s.RUNNING) == s.RUNNING
    for target in (s.RUNNING, s.SUCCEEDED, s.FAILED, s.WAITING):
        assert transition(s.RUNNING, target) == target
    for source in (s.QUEUED, s.RUNNING, s.WAITING):
        assert transition(source, s.CANCELLED) == s.CANCELLED
    for terminal in (s.SUCCEEDED, s.FAILED, s.CANCELLED):
        with pytest.raises(ValueError):
            transition(terminal, s.RUNNING)
    with pytest.raises(ValueError):
        transition(s.QUEUED, s.SUCCEEDED)


async def test_duplicate_submissions_survive_reopen(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        responses = await asyncio.gather(
            *(store.accept_turn("s", "t", "key", "你好") for _ in range(12))
        )
        original = responses[0][0]
        assert sum(created for _, created in responses) == 1
        assert all(turn.id == original.id for turn, _ in responses)

    async with SQLiteStore(tmp_path, Clock()) as store:
        assert await store.accept_turn("s", "t", "key", "你好") == (original, False)
        with pytest.raises(RequestIdConflict):
            await store.accept_turn("s", "t", "key", "different")
        snapshot = await store.snapshot("s")
        assert list(snapshot.turns) == [original]
        assert [event.type for event in await store.events_after("s", 0)] == [
            "turn.queued",
            "message.committed",
        ]


async def test_terminal_commit_and_cursor(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        queued, _ = await store.accept_turn("s", "t", "request", "hello")
        running = await store.start_run(queued.id)
        assert running is not None
        before = await store.snapshot("s")
        await store.accept_turn("other", "t", "unrelated", "private")
        await store.commit_reply(running, [{"type": "text", "text": "hi"}])
        with pytest.raises(ValueError):
            await store.commit_reply(running, [{"type": "text", "text": "again"}])

        events = await store.events_after("s", before.cursor)
        assert [event.type for event in events] == [
            "message.committed",
            "turn.succeeded",
        ]
        after = await store.snapshot("s")
        assert not after.turns
        assert after.cursor == events[-1].id
        assert len(after.messages) == 2
        assert after.messages[-1]["id"] == events[0].id
        assert after.messages[-1]["content"] == [{"type": "text", "text": "hi"}]
