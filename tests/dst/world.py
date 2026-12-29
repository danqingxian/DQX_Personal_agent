"""Everything outside the kernel: tools with real effects, a scripted agent, a gate."""

import asyncio
import random
import sqlite3
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass

from dqx.runtime.types import (
    Approval,
    Block,
    Decision,
    Deferred,
    Event,
    Replay,
    Run,
    ToolCall,
    ToolOutcome,
    ToolWrite,
    Turn,
)

from .check import Checker

# One tool per promise a real tool can make about being run again.
TOOLS = {
    "read": Replay.SAFE,
    "put": Replay.QUERY,
    "send": Replay.NEVER,
    "pay": Replay.NEVER,
    "book": Replay.NEVER,
    "note": Replay.SAFE,
    "child": Replay.SAFE,
}
GATED = {"pay"}
# A lost booking shows up in what "read" returns.
OBSERVERS = {"book": frozenset({"read"})}
CURRENT_RUN: ContextVar[int] = ContextVar("run")


class ModelDown(Exception):
    pass


class ToolCrashed(Exception):
    pass


@dataclass(frozen=True)
class Effect:
    execution_id: str
    name: str
    turn: str
    run: int
    at: float
    # The run no longer held the turn when its effect landed.
    stale: bool


class World:
    """The part of reality that a crash does not roll back."""

    def __init__(
        self, rng: random.Random, checker: Checker, menu: Sequence[str]
    ) -> None:
        self.rng = rng
        # The tools of this seed. With all of them in every seed, two that only
        # matter together would rarely meet.
        self.menu = menu
        self.checker = checker
        self.effects: list[Effect] = []
        self.flags: set[str] = set()
        self.trouble = True  # models and tools fail at random until faults stop
        self.trace: Callable[[str], None] = checker.trace

    def happened(self, execution_id: str) -> bool:
        return any(e.execution_id == execution_id for e in self.effects)

    async def pause(self, mean: float) -> None:
        await asyncio.sleep(self.rng.expovariate(1 / mean))

    def stale(self, turn_id: str) -> bool:
        """Whether the current run no longer holds this turn."""
        turn = self.checker.turns[turn_id]
        return (
            turn.run != CURRENT_RUN.get()
            or turn.expires is None
            or turn.expires <= self.checker.now()
        )

    def act(self, call: ToolCall) -> None:
        """The effect itself. Rules 2 and 3 say its intent is already on disk."""
        known = self.checker.calls.get(call.execution_id)
        run, stale = CURRENT_RUN.get(), self.stale(call.turn)
        self.trace(
            f"EFFECT {call.name} {call.execution_id} by run {run}{' (stale)' * stale}"
        )
        self.checker.expect(
            known is not None and (known.state == "RUNNING" or stale),
            "intent.missing_at_effect",
            f"{call.execution_id} acted while recorded as {known and known.state}",
            call.turn,
        )
        self.effects.append(
            Effect(
                call.execution_id, call.name, call.turn, run, self.checker.now(), stale
            )
        )


def create_notes(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS notes(execution_id TEXT)")


class Tools:
    def __init__(self, world: World) -> None:
        self.world = world

    def replay(self, name: str) -> Replay:
        return TOOLS[name]

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        await self.world.pause(0.5)
        return ToolOutcome("found") if self.world.happened(call.execution_id) else None

    async def start(self, call: ToolCall) -> ToolOutcome:
        if call.name == "note":
            return ToolWrite(write=lambda db, turn: _note(db, call))
        if call.name == "child":
            return ToolWrite(
                write=lambda db, turn: Deferred(kind="child", handle="h", prompt={})
            )
        world = self.world
        # A lease can run out during a call. Nothing should begin after it did.
        world.checker.expect(
            TOOLS[call.name] == Replay.SAFE or not world.stale(call.turn),
            "fence.call_after_lease",
            f"{call.execution_id} began after its run had lost the turn",
            call.turn,
        )
        await world.pause(2)
        if world.trouble and world.rng.random() < 0.04:
            # Like a mail server that hangs up: an error says nothing about the effect.
            if world.rng.random() < 0.5:
                world.act(call)
            raise ToolCrashed
        if world.trouble and world.rng.random() < 0.04:
            return ToolOutcome("refused by the service", True)
        world.act(call)
        await world.pause(2)
        return ToolOutcome(f"receipt {call.execution_id}")


def _note(db: sqlite3.Connection, call: ToolCall) -> ToolOutcome:
    db.execute("INSERT INTO notes VALUES(?)", (call.execution_id,))
    return ToolOutcome("noted")


class Gate:
    def __init__(self, world: World) -> None:
        self.world = world

    def decide(self, call: ToolCall, turn: Turn, history: Sequence[Event]) -> Decision:
        if call.name not in GATED:
            return "allow"
        return Approval(
            "always", self.world.checker.now() + self.world.rng.uniform(5, 200)
        )


class Agent:
    """ChatAgent's loop: settle, maybe park, read the inbox, ask the model.

    ChatAgent also fails a Turn itself when the model stays down. This one leaves that
    to the kernel, whose limit is under test.
    """

    def __init__(self, world: World, now: Callable[[], float]) -> None:
        self.world = world
        self.now = now

    async def run(self, run: Run) -> None:
        CURRENT_RUN.set(run.number)
        while not run.finished:
            await run.settle()
            if run.finished or await self._parked(run):
                return
            await run.inbox()
            waiting = self._check_transcript(run)
            await self.world.pause(3)
            if self.world.trouble and self.world.rng.random() < 0.05:
                raise ModelDown
            await run.preview(0, "draft")
            await run.reply(self._answer(run, waiting))

    async def _parked(self, run: Run) -> bool:
        """A third of the turns need an outside condition, half of them after a reply."""
        on = f"flag:{run.turn.request_id}"
        number = int(run.turn.request_id.rpartition("-")[2])
        if number % 3 or _outstanding(run) or (number % 2 and not _replies(run)):
            return False
        while on not in self.world.flags:
            await self.world.pause(0.2)
            if await run.wait(on, self.now() + 60 + self.world.rng.random() * 200):
                return True
        return False

    def _check_transcript(self, run: Run) -> bool:
        """Rules 4 and 7: the model sees everything committed. True if a card is open."""
        events = [e for e in run.history() if e.turn == run.turn.id]
        shown = [e.data for e in events if e.type == "message.committed"]
        committed = self.world.checker.turns[run.turn.id].messages
        self.world.checker.expect(
            shown == committed or self.world.stale(run.turn.id),
            "transcript.behind_the_log",
            f"model sees {len(shown)} of {len(committed)} messages",
            run.turn.id,
        )
        open_calls = _outstanding(run)
        for call in open_calls:
            self.world.checker.expect(
                call
                in {e.data["call_id"] for e in events if e.type == "tool.requested"},
                "transcript.call_without_intent",
                f"model sees {call}, which nothing will ever answer",
                run.turn.id,
            )
        cards = {
            e.data["id"]
            for e in events
            if e.type == "interaction.requested"
            and e.data["kind"] in {"approval", "reconcile"}
        } - {e.data["id"] for e in events if e.type == "interaction.resolved"}
        return bool(cards)

    def _answer(self, run: Run, waiting: bool) -> list[Block]:
        rng = self.world.rng
        if waiting or _replies(run) >= 5 or rng.random() < 0.3:
            return [{"type": "text", "text": "done"}]
        return [
            {
                "type": "tool_use",
                "id": f"c{rng.randrange(16**6):06x}",
                "name": rng.choice(self.world.menu),
                "input": {},
            }
            for _ in range(rng.choice([1, 1, 2, 3]))
        ]


def _replies(run: Run) -> int:
    return sum(
        e.turn == run.turn.id
        and e.type == "message.committed"
        and e.data["role"] == "assistant"
        for e in run.history()
    )


def _outstanding(run: Run) -> set[str]:
    proposed: set[str] = set()
    for event in run.history():
        if event.turn != run.turn.id or event.type != "message.committed":
            continue
        for block in event.data["content"]:
            if block["type"] == "tool_use":
                proposed.add(block["id"])
            if block["type"] == "tool_result":
                proposed.discard(block["tool_use_id"])
    return proposed
