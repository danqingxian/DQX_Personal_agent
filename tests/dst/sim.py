"""One seed, one history: several Runtimes on one database, clients, and faults."""

import asyncio
import gc
import hashlib
import random
import shutil
import sqlite3
import sys
import traceback
import warnings
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import Context
from dataclasses import dataclass, field
from inspect import signature
from pathlib import Path
from tempfile import mkdtemp
from types import ModuleType, TracebackType
from typing import Any, Literal
from unittest.mock import patch

from dqx.runtime import store as storage
from dqx.runtime.events import Connection
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore, complete
from dqx.runtime.types import (
    Event,
    InteractionAlreadyAnswered,
    Replay,
    RequestIdConflict,
    ToolOutcome,
    Turn,
    TurnClosed,
)

from .check import OPEN, Checker, Violation
from .loop import PROCESS, Job, Killed, Loop, Process
from .world import GATED, OBSERVERS, TOOLS, Agent, Gate, Tools, World, create_notes

SESSIONS = ("s1", "s2")
THREADS = ("a", "b")
# "lost_ack" is a commit that landed although SQLite reported an error.
FAULT_KINDS = ("kill", "freeze", "clock", "sqlite", "lost_ack")
DISK = {"sqlite", "lost_ack"}
CRASHPOINTS = [
    "answer.committed",
    "lease.renewed",
    "model.done",
    "model.streaming",
    "reply.committed",
    "run.started",
    "submit.committed",
    "tool.applied",
    "tool.recorded",
    "tool.started",
    "turn.waiting",
]
BUSY = 120.0  # virtual seconds of client traffic and faults
# After faults stop: leases of 30 s, at most 3 runs each, a few turns per thread,
# and clocks that may have jumped back 120 s. Anything slower is stuck.
SETTLE = 1500.0
RESTART = 3.0  # systemd's RestartSec for DQX
WAKE = 10.0  # a healthy machine starts a turn sooner than this after its signal


class Disconnected(Exception):
    """The client does not know whether its command was accepted."""


class FaultyConnection(Connection):
    """Fails one transaction: at a chosen statement, at its commit, or just after it."""

    fault: "Fault | None" = None
    struck = False
    left = 0

    def arm(self, fault: "Fault | None") -> None:
        self.fault, self.struck = fault, False
        self.left = int(fault.size) if fault else 0

    def _fail(self) -> sqlite3.OperationalError:
        self.fault, self.struck = None, True
        return sqlite3.OperationalError("disk I/O error")

    def execute(  # sqlite3 keeps the type of its parameters private
        self,
        sql: str,
        parameters: Any = (),  # noqa: ANN401
        /,
    ) -> sqlite3.Cursor:
        if self.fault and self.fault.point and sql == "BEGIN":
            self.fault = None  # Polling is mostly reads. This fault waits for a write.
        if self.fault and self.fault.kind == "sqlite":
            self.left -= 1
            if self.left < 0:
                raise self._fail()
        return super().execute(sql, parameters)

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> Literal[False]:
        if kind is not None or self.fault is None:
            return super().__exit__(kind, error, trace)
        if self.fault.kind == "sqlite":
            failure = self._fail()
            super().__exit__(type(failure), failure, None)
            raise failure
        super().__exit__(None, None, None)
        raise self._fail()


@dataclass(frozen=True)
class Fault:
    """Armed at a time, it strikes after some steps or at a named crash point."""

    kind: str
    at: float
    slot: int
    steps: int
    point: str | None
    size: float

    def __str__(self) -> str:
        where = f"at {self.point}" if self.point else f"after {self.steps} steps"
        return f"{self.kind}(p{self.slot}, t={self.at:.0f}, {where}, {self.size:+.0f})"


def draw_faults(rng: random.Random, kinds: Sequence[str], slots: int) -> list[Fault]:
    faults = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.choice(FAULT_KINDS)
        size = {
            "kill": rng.uniform(0.5, 40),
            "freeze": rng.uniform(5, 120),
            "clock": rng.uniform(-120, 120),
            "sqlite": rng.randrange(8),
            "lost_ack": 0,
        }[kind]
        fault = Fault(
            kind,
            rng.uniform(0, BUSY),
            rng.randrange(slots),
            rng.randrange(40),
            rng.choice(CRASHPOINTS) if rng.random() < 0.4 else None,
            size,
        )
        if kind in kinds:
            faults.append(fault)
    return sorted(faults, key=lambda f: f.at)


@dataclass
class Report:
    seed: int
    faults: list[Fault]
    violations: list[Violation]
    trace: list[str]
    digest: str
    turns: Counter[str]
    coverage: Counter[str]
    effects: int
    known_limit: int
    seconds: float

    @property
    def kinds(self) -> set[str]:
        return {v.kind for v in self.violations}


class Ordered[T](dict[T, None]):
    """A set whose order never depends on where objects are in memory."""

    def add(self, item: T) -> None:
        self[item] = None

    def remove(self, item: T) -> None:
        del self[item]


class Store(SQLiteStore):
    """The real store, plus a note of which run is behind each write, and of how
    many times in a row this process failed to see which turns are open."""

    writer: tuple[str, int, str] | None = None
    failed_looks = 0

    async def open_turns(self) -> list[Turn]:
        self.failed_looks += 1
        turns = await super().open_turns()
        self.failed_looks = 0
        return turns

    def _open(self) -> sqlite3.Connection:
        db = super()._open()
        db.execute("PRAGMA synchronous=OFF")  # no power loss is simulated
        return db

    async def _write[T](
        self,
        turn: Turn,
        action: Callable[[sqlite3.Connection, Turn], T],
        *,
        allow_inflight: bool = False,
    ) -> T:
        def noted(db: sqlite3.Connection, current: Turn) -> T:
            self.writer = (turn.id, turn.runs, self.owner)
            return action(db, current)

        return await super()._write(turn, noted, allow_inflight=allow_inflight)


@dataclass
class Slot:
    """A place where a Runtime runs; systemd starts a new process there after a death."""

    number: int
    process: Process | None = None
    store: Store | None = None
    runtime: Runtime | None = None
    calls: Ordered[asyncio.Future[Any]] = field(default_factory=Ordered)
    generation: int = 0


class Sim:
    def __init__(self, seed: int, kinds: Sequence[str], skip: frozenset[int]) -> None:
        self.seed = seed
        self.rng = random.Random(f"{seed}:world")
        shape = random.Random(f"{seed}:shape")
        self.slots = [Slot(n) for n in range(shape.randint(1, 3))]
        self.turn_count = shape.randint(2, 7)
        menu = shape.sample(list(TOOLS), shape.randint(2, len(TOOLS)))
        self.drawn = draw_faults(
            random.Random(f"{seed}:faults"), kinds, len(self.slots)
        )
        self.faults = [f for n, f in enumerate(self.drawn) if n not in skip]
        self.armed: list[Fault] = []
        self.path = Path(mkdtemp(prefix="dst-"))
        self.loop = Loop(self.rng, self._job)
        self.skew = 0.0
        self.lines: list[str] = []
        self.coverage: Counter[str] = Counter()
        sqlite3.connect(self.path / "dqx.sqlite").close()
        harmless = {name for name, replay in TOOLS.items() if replay == Replay.SAFE}
        # A kernel from before observers asks the owner about every lost write. It
        # never promised to refuse the next one, so that rule is not held against it.
        known = "observers" in signature(Runtime).parameters
        self.options: dict[str, Any] = {"observers": OBSERVERS} if known else {}
        self.checker = Checker(
            self.path / "dqx.sqlite",
            self.now,
            self.trace,
            GATED,
            harmless,
            OBSERVERS if known else {},
        )
        self.world = World(self.rng, self.checker, menu)
        self.calm = False
        self.disturbed = 0.0  # when something last went wrong with a process or clock
        self.signalled: dict[str, float] = {}  # condition -> when its signal was taken
        self.acked: dict[tuple[str, str], str] = {}  # (session, request) -> turn
        self.decided: dict[str, str] = {}  # card -> request that was accepted
        self.refused: set[tuple[str, str]] = set()
        self.streams: dict[str, list[int]] = {s: [] for s in SESSIONS}

    def now(self) -> float:
        """The wall clock of the one machine all processes share."""
        return 1_000_000 + self.loop.time() + self.skew

    def trace(self, line: str) -> None:
        self.lines.append(f"{self.loop.time():9.3f} {line}")

    # Processes and faults

    def start(self, slot: Slot) -> None:
        slot.generation += 1
        process = slot.process = Process(f"p{slot.number}.{slot.generation}")
        process.before_step = lambda: self._step(slot)
        self.trace(f"{process.name} starts")
        self.disturbed = self.loop.time()
        process.context.run(self.loop.create_task, self._serve(slot, process))

    async def _serve(self, slot: Slot, process: Process) -> None:
        agent = Agent(self.world, self.now)
        tools, gate = Tools(self.world), Gate(self.world)
        try:
            async with (
                Store(self.path, self) as store,
                Runtime(store, agent, tools, gate, **self.options) as runtime,
            ):
                # Readers are woken in the order of this set. Under another name in
                # another kernel, seeds would silently stop replaying.
                assert runtime._subscribers == set()
                runtime._subscribers = Ordered()  # type: ignore[assignment]
                await store.transaction(create_notes)
                slot.store, slot.runtime = store, runtime
                await asyncio.Event().wait()
        except Exception as error:  # noqa: BLE001 - whatever ended the process
            # Garbage collection still runs the handlers of a dead process.
            if not process.dead:
                self._exited(slot, process, error)

    def _exited(self, slot: Slot, process: Process, error: Exception) -> None:
        where, cause = _root(error)
        self.trace(f"{process.name} exits: {cause!r} in {where}")
        store = slot.store
        if isinstance(cause, sqlite3.Error) and store and store.failed_looks >= 3:
            # Storage that stays broken should end the process, for its supervisor.
            self.coverage["exit after three failed looks"] += 1
        elif isinstance(cause, sqlite3.Error):
            self.checker.report("runtime.exit_on_sqlite_error", where)
        else:
            self.checker.report("runtime.exit", f"{cause!r} in {where}")
        self._die(slot, RESTART)

    def _die(self, slot: Slot, delay: float) -> None:
        process = slot.process
        if process is None or process.dead:
            return
        process.dead = True
        slot.store = slot.runtime = None
        for call in list(slot.calls):
            if not call.done():
                call.set_exception(Disconnected())
        slot.calls.clear()
        self.loop.call_later(delay, self.start, slot, context=_outside())

    def _strike(self, slot: Slot, fault: Fault) -> None:
        self.armed.remove(fault)
        process = slot.process
        assert process
        self.trace(f"FAULT {process.name} {fault}")
        self.coverage[f"fault {fault.kind}"] += 1
        if fault.point:
            self.coverage[f"{fault.kind} at {fault.point}"] += 1
        if fault.kind == "kill":
            self._die(slot, fault.size)
        else:
            process.frozen = True
            self.loop.call_later(fault.size, self._thaw, process, context=_outside())

    def _thaw(self, process: Process) -> None:
        self.disturbed = self.loop.time()
        self.loop.thaw(process)

    def _step(self, slot: Slot) -> None:
        for fault in self.armed:
            if (
                fault.slot == slot.number
                and fault.kind in {"kill", "freeze"}
                and fault.point is None
                and slot.process
            ):
                if slot.process.steps >= fault.steps:
                    self._strike(slot, fault)
                return

    def crashpoint(self, name: str) -> None:
        self.coverage[f"point {name}"] += 1
        process = PROCESS.get()
        slot = next((s for s in self.slots if s.process is process), None)
        if slot is None or process is None:
            return
        for fault in self.armed:
            if fault.kind not in DISK and (fault.slot, fault.point) == (
                slot.number,
                name,
            ):
                self._strike(slot, fault)
                if process.dead:
                    raise Killed
                return

    def _arm(self, fault: Fault) -> None:
        if fault not in self.faults:
            return
        if fault.kind == "clock":
            self.skew += fault.size
            self.disturbed = self.loop.time()
            self.trace(f"FAULT {fault}")
            self.coverage["fault clock"] += 1
            return
        process = self.slots[fault.slot].process
        if process:
            process.steps = 0
        self.armed.append(fault)

    def _job(self, process: Process | None, job: Job) -> object:
        """Run one queued job of a process's writer thread, perhaps with a disk error."""
        slot = next((s for s in self.slots if s.process is process), None)
        store = slot.store if slot else None
        if slot is None or process is None or store is None:
            return job()  # opening or closing the database
        db = store._db
        assert isinstance(db, FaultyConnection)
        fault = next(
            (f for f in self.armed if f.kind in DISK and f.slot == slot.number), None
        )
        db.arm(fault if fault and process.steps >= fault.steps else None)
        store.writer = None
        try:
            return job()
        finally:
            if fault and db.struck:
                self.armed.remove(fault)
                self.trace(f"FAULT {process.name} {fault}")
                self.coverage[f"fault {fault.kind}"] += 1
                self.disturbed = self.loop.time()
            self.checker.committed(store.writer, process.name)
            self._woken()

    def _woken(self) -> None:
        """Rule 6: a turn that waits for a signal starts when it comes, not at its deadline."""
        now = self.loop.time()
        if any(
            slot.runtime is None or slot.process is None or slot.process.frozen
            for slot in self.slots
        ):
            self.disturbed = now
        for turn in self.checker.unfinished():
            on = turn.wait.get("on") if turn.wait else None
            since = max(self.signalled.get(on or "", now), self.disturbed)
            self.checker.expect(
                now - since < WAKE,
                "signal.not_woken",
                f"still parked {now - since:.0f} s after the signal on {on}",
                turn.id,
            )

    # Clients

    async def request[T](
        self, label: str, command: Callable[[Runtime], Awaitable[T]]
    ) -> T:
        """Send a command to some process until one of them answers."""
        while True:
            slot = self.rng.choice(self.slots)
            if slot.runtime is None or slot.process is None:
                await asyncio.sleep(0.5)
                continue
            reply: asyncio.Future[T] = self.loop.create_future()
            slot.calls.add(reply)
            slot.process.context.run(
                self.loop.create_task, _handle(command, slot.runtime, reply)
            )
            try:
                async with asyncio.timeout(5):
                    return await asyncio.shield(reply)
            except (TimeoutError, Disconnected, sqlite3.OperationalError) as error:
                reply.add_done_callback(lambda late: late.exception())
                self.trace(f"client retries {label} after {type(error).__name__}")
                await asyncio.sleep(self.rng.expovariate(1))
            finally:
                slot.calls.pop(reply, None)

    def _again(self) -> bool:
        return self.rng.random() < 0.25

    async def _submit(self, number: int) -> None:
        await asyncio.sleep(self.rng.uniform(0, BUSY * 0.7))
        session, thread = self.rng.choice(SESSIONS), self.rng.choice(THREADS)
        key, text = f"submit-{number}", f"text {number}"

        async def send(runtime: Runtime) -> Turn:
            return (await runtime.submit(session, thread, key, text))[0]

        turn = await self.request(key, send)
        self.trace(f"client got {turn.id} for {key}")
        self.acked[session, key] = turn.id
        self.checker.expect(
            turn.id in self.checker.turns,
            "submit.acknowledged_before_commit",
            key,
            turn.id,
        )
        if self._again():
            repeat = await self.request(key, send)
            self.checker.expect(
                repeat.id == turn.id,
                "submit.retry_made_another_turn",
                f"{key} is {turn.id} and {repeat.id}",
                turn.id,
            )
        if self._again():
            try:
                await self.request(
                    key + " changed",
                    lambda runtime: runtime.submit(session, thread, key, "other"),
                )
            except RequestIdConflict:
                pass
            else:
                self.checker.report("submit.conflict_accepted", key, turn.id)
        for extra in range(self.rng.choice([0, 0, 1, 2])):
            await self.world.pause(8)
            await self._interject(session, turn.id, f"steer-{number}{extra}")
        if self.rng.random() < 0.15:
            await self.world.pause(10)
            await self._cancel(session, turn.id, f"cancel-{number}")
        if number % 3 == 0:
            await self.world.pause(40)
            await self._raise_flag(f"flag:{key}")

    async def _interject(self, session: str, turn: str, key: str) -> None:
        for _ in range(1 + self._again()):
            try:
                await self.request(key, lambda r: r.steer(turn, key, f"text {key}"))
            except TurnClosed:
                self.refused.add((session, key))
                return
            self.acked[session, key] = turn

    async def _cancel(self, session: str, turn: str, key: str) -> None:
        for _ in range(1 + self._again()):
            try:
                await self.request(key, lambda r: r.cancel(turn, key))
            except TurnClosed:
                self.refused.add((session, key))
                return
            self.acked[session, key] = turn

    async def _raise_flag(self, on: str) -> None:
        self.world.flags.add(on)
        await self.request(f"signal {on}", lambda runtime: runtime.signal(on))
        self.checker.signalled.add(on)
        self.signalled[on] = self.loop.time()

    async def _owner(self, name: str) -> None:
        """Answers cards from what the outside world really shows. Two of them race."""
        while True:
            await self.world.pause(8 if not self.calm else 2)
            cards = [c for c in self.checker.cards.values() if c["status"] == "open"]
            if not cards:
                continue
            card = self.rng.choice(cards)
            if not self.calm and self.rng.random() < 0.3:
                continue
            # A frozen process may run this command long after we gave up on it,
            # so each command gets variables of its own.
            await self._answer(card, f"{name}:{card['id']}")

    async def _answer(self, card: dict[str, Any], key: str) -> None:
        async def finish(runtime: Runtime) -> None:
            store = runtime.store
            assert isinstance(store, SQLiteStore)
            outcome = ToolOutcome("child done")
            await store.transaction(
                lambda db: complete(db, card["id"], key, outcome, self.now())
            )
            runtime.wake()

        async def respond(runtime: Runtime) -> None:
            await runtime.respond(card["id"], key, {"decision": decision})

        try:
            if card["kind"] == "child":
                await self.request(key, finish)
                return
            decision = self._decide(card)
            for _ in range(1 + self._again()):
                await self.request(key, respond)
                winner = self.decided.setdefault(card["id"], key)
                self.checker.expect(
                    winner == key,
                    "card.two_answers_accepted",
                    f"{winner} and {key}",
                    card["turn"],
                )
        except (InteractionAlreadyAnswered, RequestIdConflict):
            # Someone else was first. It is never news about one's own answer.
            self.checker.expect(
                card.get("answered_by") != key,
                "card.retry_refused",
                f"{key} was accepted, then refused when sent again",
                card["turn"],
            )

    def _decide(self, card: dict[str, Any]) -> str:
        if card["kind"] == "approval":
            return "approve" if self.rng.random() < 0.8 else "deny"
        done = self.world.happened(card["execution_id"])
        return "happened" if done else "did_not_happen"

    async def _reader(self, session: str) -> None:
        """A browser that reconnects with its last event id."""
        seen = self.streams[session]
        while True:
            slot = self.rng.choice(self.slots)
            if slot.runtime is None or slot.process is None:
                await asyncio.sleep(1)
                continue
            broken: asyncio.Future[None] = self.loop.create_future()
            slot.calls.add(broken)
            slot.process.context.run(
                self.loop.create_task,
                _pump(slot.runtime, session, seen, broken),
            )
            try:
                await broken
            except Disconnected:
                await asyncio.sleep(1)

    # The run

    async def _play(self) -> None:
        for slot in self.slots:
            self.start(slot)
        for (
            fault
        ) in self.drawn:  # a timer takes a random draw, so skipped faults have one
            self.loop.call_later(fault.at, self._arm, fault)
        background = [
            asyncio.create_task(self._owner("o1")),
            asyncio.create_task(self._owner("o2")),
            *(asyncio.create_task(self._reader(s)) for s in SESSIONS),
        ]
        work = [
            asyncio.create_task(self._submit(n), name=f"submit-{n}")
            for n in range(self.turn_count)
        ]
        await asyncio.sleep(BUSY)
        self._quiet()
        for _ in range(int(SETTLE)):
            if (
                all(task.done() for task in work)
                and not self.checker.unfinished()
                and self._read_everything()
            ):
                break
            await asyncio.sleep(1)
        for task in work + background:
            if task.done():
                if error := task.exception():
                    self.checker.report("client.unexpected_error", repr(error))
            elif task in work:
                self.checker.report("client.never_answered", task.get_name())
            task.cancel()

    def _quiet(self) -> None:
        """Faults stop, frozen processes wake, every awaited condition holds."""
        self.trace("faults stop")
        self.calm, self.world.trouble = True, False
        self.armed.clear()
        for slot in self.slots:
            if slot.process and slot.process.frozen:
                self._thaw(slot.process)

    def _read_everything(self) -> bool:
        return all(
            seen == self.checker.sequence.get(session, [])
            for session, seen in self.streams.items()
        )

    def _final(self) -> None:
        checker = self.checker
        for turn in checker.turns.values():
            checker.expect(
                turn.status not in OPEN,
                f"liveness.stuck_{turn.status.lower()}",
                f"still {turn.status} on {turn.wait} {SETTLE:.0f} s after faults stopped",
                turn.id,
            )
        for (session, key), turn in self.acked.items():
            count = checker.requests[session, key]
            cancels = key.startswith("cancel")
            checker.expect(
                count == (0 if cancels else 1),
                "request.not_applied_once",
                f"{key} was applied {count} times",
                turn,
            )
            if cancels:
                checker.expect(
                    checker.turns[turn].status in {"CANCELLED", *OPEN},
                    "cancel.ignored",
                    f"{key} was accepted, the turn ended {checker.turns[turn].status}",
                    turn,
                )
        for session, key in sorted(self.refused):
            checker.expect(
                checker.requests[session, key] == 0,
                "request.refused_but_applied",
                key,
            )
        for session, seen in self.streams.items():
            wanted = checker.sequence.get(session, [])
            checker.expect(
                seen == wanted,
                "stream.gap_or_repeat",
                f"{session}: read {len(seen)} of {len(wanted)} events",
            )
        self._effects()

    def _effects(self) -> None:
        """Rule 5, against the ledger the kernel cannot see."""
        checker = self.checker
        by_call: dict[str, list[bool]] = {}
        for effect in self.world.effects:
            by_call.setdefault(effect.execution_id, []).append(effect.stale)
        for key, stale in by_call.items():
            call = checker.calls[key]
            if TOOLS[call.name] == Replay.SAFE or len(stale) == 1:
                pass
            elif any(stale) and call.cleared:
                # The first call was still on its way when the owner looked, saw
                # nothing and said so. Only the service itself could tell them apart.
                self.coverage["known limit"] += 1
                self.trace(f"known limit: {key} acted {len(stale)} times, once stale")
            else:
                checker.report("effect.repeated", f"{key} x{len(stale)}", call.turn)
            checker.expect(
                call.state != "DENIED", "approval.denied_yet_acted", key, call.turn
            )
        notes = Counter(
            row[0] for row in checker.db.execute("SELECT execution_id FROM notes")
        )
        for key, call in checker.calls.items():
            done = call.state == "SUCCEEDED" and not call.confirmed
            if call.name == "note":
                checker.expect(
                    notes[key] == int(done),
                    "effect.local_write_not_once",
                    f"{key} wrote {notes[key]} rows, state {call.state}",
                    call.turn,
                )
            elif call.name != "child":
                checker.expect(
                    not done or key in by_call,
                    "effect.reported_but_absent",
                    key,
                    call.turn,
                )

    def run(self) -> Report:
        try:
            self.loop.run_until_complete(self._play())
            self._final()
            for context in self.loop.errors:
                error = context.get("exception")
                if not isinstance(error, (Disconnected, Killed)):
                    self.checker.report("loop.error", f"{context['message']} {error!r}")
            text = "\n".join(self.lines)
            return Report(
                self.seed,
                self.faults,
                self.checker.violations,
                self.lines,
                hashlib.sha256(text.encode()).hexdigest()[:16],
                Counter(t.status for t in self.checker.turns.values()),
                self.coverage + self.checker.edges,
                len(self.world.effects),
                self.coverage["known limit"],
                self.loop.time(),
            )
        finally:
            self.checker.db.close()
            for slot in self.slots:
                if slot.process:
                    slot.process.dead = True
            shutil.rmtree(self.path, ignore_errors=True)


async def _handle[T](
    command: Callable[[Runtime], Awaitable[T]],
    runtime: Runtime,
    reply: asyncio.Future[T],
) -> None:
    try:
        result = await command(runtime)
    except Exception as error:  # noqa: BLE001 - the server turns it into a response
        if not reply.done():
            reply.set_exception(error)
    else:
        if not reply.done():
            reply.set_result(result)


async def _pump(
    runtime: Runtime, session: str, seen: list[int], broken: asyncio.Future[None]
) -> None:
    try:
        async for frame in runtime.subscribe(session, seen[-1] if seen else 0):
            if broken.done():
                return
            if isinstance(frame, Event):
                seen.append(frame.id)
    except sqlite3.OperationalError:
        if not broken.done():
            broken.set_exception(Disconnected())


def _root(error: Exception) -> tuple[str, BaseException]:
    """Which kernel functions the error passed through, and what it was."""
    cause: BaseException = error
    while isinstance(cause, BaseExceptionGroup):
        cause = cause.exceptions[0]
    frames = [
        f"{Path(frame.filename).name}:{frame.name}"
        for frame in traceback.extract_tb(cause.__traceback__)
        if "dqx/runtime" in frame.filename
    ]
    return " > ".join(frames[:3]), cause


def _outside() -> Context:
    """A context that belongs to no simulated process, for the machine itself."""
    return Context()


def _kernel_modules() -> Iterator[ModuleType]:
    for name, module in sorted(sys.modules.items()):
        if name.startswith("dqx.runtime."):
            yield module


@contextmanager
def _patched(sim: Sim) -> Iterator[None]:
    """Seeded ids and simulated crash points, in every kernel module that uses them."""

    class Id:
        count = 0

        def __init__(self) -> None:
            Id.count += 1
            self.hex = f"id{Id.count:04d}"

    replacements = {"uuid4": Id, "crashpoint": sim.crashpoint}
    patches = [
        patch.object(module, name, value)
        for module in _kernel_modules()
        if module.__name__ != "dqx.runtime.crash"
        for name, value in replacements.items()
        if hasattr(module, name)
    ]
    patches.append(patch.object(storage, "Connection", FaultyConnection))
    for item in patches:
        item.start()
    try:
        yield
    finally:
        for item in patches:
            item.stop()


@contextmanager
def _silent_collection() -> Iterator[None]:
    """Collect the coroutines of dead processes here, not at some later moment."""
    loud, sys.unraisablehook = sys.unraisablehook, lambda _: None
    try:
        yield
    finally:
        with warnings.catch_warnings(action="ignore"):
            gc.collect()
        sys.unraisablehook = loud


def run(
    seed: int,
    kinds: Sequence[str] = FAULT_KINDS,
    skip: frozenset[int] = frozenset(),
) -> Report:
    with _silent_collection():
        sim = Sim(seed, kinds, skip)
        with _patched(sim):
            report = sim.run()
        del sim
    return report
