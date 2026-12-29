import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Sequence
from types import TracebackType
from typing import Any, Self
from uuid import NAMESPACE_URL, uuid5

from .crash import crashpoint
from .types import (
    Agent,
    Approval,
    Block,
    Delta,
    Event,
    Executor,
    Fenced,
    Gate,
    Records,
    Replay,
    Snapshot,
    Stopped,
    Store,
    ToolCall,
    ToolOutcome,
    ToolState,
    Turn,
)

_RENEW_EVERY = 10.0
_RECOVERY = {
    ToolState.PENDING: {policy: "start" for policy in Replay},
    ToolState.RUNNING: {
        Replay.SAFE: "start",
        Replay.QUERY: "query",
        Replay.NEVER: "unknown",
    },
}


class _Subscriber:
    def __init__(self, session: str) -> None:
        self.session = session
        self.ready = asyncio.Event()
        self.deltas: deque[Delta] = deque(maxlen=64)


class Runtime:
    def __init__(
        self,
        store: Store,
        agent: Agent,
        executor: Executor | None = None,
        gate: Gate | None = None,
    ) -> None:
        self.store = store
        self.agent = agent
        self.executor = executor
        self.gate = gate
        self._subscribers: set[_Subscriber] = set()
        self._ready = asyncio.Event()
        self._signals = 0

    async def __aenter__(self) -> Self:
        self._tasks = asyncio.TaskGroup()
        await self._tasks.__aenter__()
        self._loop = self._tasks.create_task(self._claim())
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._loop.cancel()
        await self._tasks.__aexit__(kind, error, traceback)

    def wake(self) -> None:
        self._ready.set()

    async def signal(self, on: str) -> None:
        """Wake the turns parked on `on`; a run that has not parked yet re-checks."""
        self._signals += 1
        for session in await self.store.wake(on):
            self._notify(session)
        self.wake()

    async def steer(self, turn_id: str, request_id: str, text: str) -> dict[str, Any]:
        return await self._control(turn_id, request_id, "steer", text)

    async def cancel(self, turn_id: str, request_id: str) -> dict[str, Any]:
        return await self._control(turn_id, request_id, "cancel", None)

    async def _control(
        self, turn_id: str, request_id: str, kind: str, text: str | None
    ) -> dict[str, Any]:
        receipt = await self.store.control(turn_id, request_id, kind, text)
        self._notify(receipt["session"])
        self.wake()
        return receipt

    async def respond(
        self, interaction: str, request_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]:
        receipt = await self.store.respond(interaction, request_id, answer)
        crashpoint("answer.committed")
        self._notify(receipt["session"])
        self.wake()
        return receipt

    async def submit(
        self, session: str, thread: str, request_id: str, text: str
    ) -> tuple[Turn, bool]:
        turn, created = await self.store.accept_turn(session, thread, request_id, text)
        crashpoint("submit.committed")
        self._notify(session)
        self._ready.set()
        return turn, created

    async def snapshot(self, session: str) -> Snapshot:
        return await self.store.snapshot(session)

    def _notify(self, session: str, delta: Delta | None = None) -> None:
        for reader in self._subscribers:
            if reader.session != session:
                continue
            if delta:
                reader.deltas.append(delta)
            reader.ready.set()

    async def subscribe(
        self, session: str, after: int
    ) -> AsyncGenerator[Event | Delta]:
        reader = _Subscriber(session)
        self._subscribers.add(reader)
        try:
            while True:
                reader.ready.clear()
                for event in await self.store.events_after(session, after):
                    after = event.id
                    if event.type in {
                        "turn.started",
                        "turn.succeeded",
                        "turn.failed",
                        "turn.cancelled",
                    }:
                        current = event.data.get("run")
                        reader.deltas = deque(
                            (
                                d
                                for d in reader.deltas
                                if d.turn != event.turn or d.run == current
                            ),
                            maxlen=reader.deltas.maxlen,
                        )
                    yield event
                # A new run may have started during the read. Deliver its start first.
                while reader.deltas and not reader.ready.is_set():
                    yield reader.deltas.popleft()
                try:
                    await asyncio.wait_for(reader.ready.wait(), 1)
                except TimeoutError:
                    continue  # Another process may have committed.
        finally:
            self._subscribers.remove(reader)

    async def _claim(self) -> None:
        busy: set[tuple[str, str]] = set()

        async def work(turn: Turn) -> None:
            try:
                await self._execute(turn)
            finally:
                busy.remove((turn.session, turn.thread))
                self._ready.set()

        async with asyncio.TaskGroup() as workers:
            while True:
                self._ready.clear()
                for turn in await self.store.open_turns():
                    key = (turn.session, turn.thread)
                    if key not in busy:
                        busy.add(key)
                        workers.create_task(work(turn))
                try:
                    await asyncio.wait_for(self._ready.wait(), 1)
                except TimeoutError:
                    continue  # Deadlines can expire without a command.

    async def _execute(self, queued: Turn) -> None:
        turn = await self.store.start_run(queued.id)
        self._notify(queued.session)
        if turn is None:
            return
        crashpoint("run.started")
        history = await self.store.thread_events(turn.session, turn.thread)
        run = Run(self, turn, history)
        try:
            async with asyncio.TaskGroup() as group:
                worker = group.create_task(self._run(run))
                while not worker.done():
                    done, _ = await asyncio.wait([worker], timeout=_RENEW_EVERY)
                    if not done:
                        await self.store.renew(turn)
                        crashpoint("lease.renewed")
                        self._notify(turn.session)
        except* (Fenced, Stopped):
            self._notify(turn.session)

    async def _run(self, run: "Run") -> None:
        try:
            await self.agent.run(run)
            if not run.finished:
                raise RuntimeError("agent returned without committing")
        except* (Fenced, Stopped):
            raise
        except* Exception as errors:  # noqa: BLE001 - all agent failures share a retry budget
            logging.getLogger(__name__).warning(
                "Turn %s run %d: %s",
                run.turn.id,
                run.number,
                type(errors.exceptions[0]).__name__,
            )
            if not run.finished:
                await asyncio.sleep(0.1 * 2 ** min(run.number - 1, 2))
                await self.store.release(run.turn)


class Run:
    def __init__(self, runtime: Runtime, turn: Turn, events: list[Event]) -> None:
        self.runtime = runtime
        self.turn = turn
        self.number = turn.runs
        self._events = events
        self.finished = False
        self._signals = runtime._signals

    def history(self) -> Sequence[Event]:
        return self._events

    async def preview(self, seq: int, text: str) -> None:
        self.runtime._notify(
            self.turn.session, Delta(self.turn.id, self.number, seq, text)
        )
        if seq == 0:
            crashpoint("model.streaming")

    async def record(self, kind: str, data: dict[str, Any]) -> None:
        await self.runtime.store.record(self.turn, kind, data)
        self.runtime._notify(self.turn.session)

    async def reply(self, content: list[Block]) -> None:
        crashpoint("model.done")
        executor = self.runtime.executor
        calls: list[ToolCall] = []
        for block in content:
            if block["type"] == "tool_use":
                if not executor:
                    raise ValueError("tool executor unavailable")
                key = uuid5(NAMESPACE_URL, f"{self.turn.id}:{block['id']}").hex
                calls.append(
                    ToolCall(
                        key,
                        self.turn.id,
                        block["id"],
                        block["name"],
                        block["input"],
                        executor.replay(block["name"]),
                    )
                )
        self.finished = await self.runtime.store.commit_reply(self.turn, content, calls)
        crashpoint("reply.committed")
        self.runtime._notify(self.turn.session)

    async def inbox(self, *, if_empty: Records = ()) -> bool:
        consumed = await self.runtime.store.inbox(self.turn, if_empty=if_empty)
        if consumed:
            self._events = await self.runtime.store.thread_events(
                self.turn.session, self.turn.thread
            )
        if consumed or if_empty:
            self.runtime._notify(self.turn.session)
        return consumed

    async def settle(self) -> None:
        store = self.runtime.store
        calls = await store.tool_calls(self.turn)
        if not calls:
            return
        # The gate must see the entire committed batch before any sibling can
        # start, including on the first run (recovery already has these events).
        if self.runtime.gate and any(call.state == ToolState.PENDING for call in calls):
            self._events = await store.thread_events(
                self.turn.session, self.turn.thread
            )
        attempts = []
        async with asyncio.TaskGroup() as tasks:
            for call in calls:
                if call.state in _RECOVERY or call.state in {
                    ToolState.WAITING,
                    ToolState.AWAITING_APPROVAL,
                    ToolState.UNKNOWN,
                }:
                    attempts.append(tasks.create_task(self._execute(call)))
        if failures := [exc for task in attempts if (exc := task.result()) is not None]:
            raise ExceptionGroup("Tool execution failed", failures)
        point = await store.apply(self.turn)
        if point:
            crashpoint(point)
        self.finished = point == "turn.waiting"
        self.runtime._notify(self.turn.session)
        self._events = await store.thread_events(self.turn.session, self.turn.thread)

    async def _execute(self, call: ToolCall) -> Exception | None:
        try:
            await self._dispatch(call)
        except Stopped:
            self.runtime._notify(self.turn.session)
        except Fenced:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised after sibling receipts commit
            # Cancelling a sibling that already acted can lose its only receipt.
            return exc
        return None

    async def _dispatch(self, call: ToolCall) -> None:
        executor = self.runtime.executor
        if not executor:
            raise ValueError("tool executor unavailable")
        store = self.runtime.store
        if call.state in {
            ToolState.AWAITING_APPROVAL,
            ToolState.UNKNOWN,
            ToolState.WAITING,
        }:
            if not await store.resolve(self.turn, call):
                return
            action = "start"
        else:
            policy = call.replay
            if call.state == ToolState.RUNNING and policy == Replay.SAFE:
                # A tool may have withdrawn replay safety since the intent was saved.
                policy = executor.replay(call.name)
            action = _RECOVERY[call.state][policy]
            if call.state == ToolState.PENDING:
                gate = self.runtime.gate
                decision = (
                    gate.decide(call, self.turn, self.history()) if gate else "allow"
                )
                if isinstance(decision, Approval):
                    await store.mark(
                        self.turn, call, ToolState.AWAITING_APPROVAL, approval=decision
                    )
                    return
                if decision != "allow":
                    await store.mark(
                        self.turn,
                        call,
                        ToolState.DENIED,
                        ToolOutcome("Permission denied", True),
                    )
                    return
                await store.mark(self.turn, call, ToolState.RUNNING)
        if action == "start":
            crashpoint("tool.started")
            self.runtime._notify(self.turn.session)
        match action:
            case "start":
                result = await executor.start(call)
            case "query":
                result = await executor.query(call)
            case _:
                result = None
        state = (
            ToolState.UNKNOWN
            if result is None
            else (ToolState.FAILED if result.is_error else ToolState.SUCCEEDED)
        )
        await self.runtime.store.mark(self.turn, call, state, result)
        crashpoint("tool.recorded")
        self.runtime._notify(self.turn.session)

    async def wait(self, on: str, deadline: float) -> bool:
        if self._signals != self.runtime._signals:
            self._signals = self.runtime._signals
            return False
        # A wake for a turn that is still RUNNING marks nothing, so a signal
        # raised after the caller's check must not be lost. Nothing awaits
        # between the comparison above and park() queueing its transaction, and
        # signal() likewise counts and queues its wake in one step. The single
        # writer commits in queue order: a signal either moved the counter
        # before the comparison, or its wake commits after the park and finds
        # the turn WAITING.
        await self.runtime.store.park(self.turn, on, deadline)
        self.finished = True
        crashpoint("turn.waiting")
        self.runtime._notify(self.turn.session)
        return True

    async def fail(self, code: str, message: str) -> None:
        await self.runtime.store.fail_turn(self.turn, code, message)
        self.finished = True
        self.runtime._notify(self.turn.session)
