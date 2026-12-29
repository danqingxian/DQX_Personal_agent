from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol

type Records = Sequence[tuple[str, dict[str, Any]]]
type Block = dict[str, Any]
type Message = dict[str, Any]


class RequestIdConflict(Exception):
    pass


class TurnStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    CANCELLED = "CANCELLED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


_TRANSITIONS = {
    TurnStatus.WAITING: {TurnStatus.RUNNING, TurnStatus.CANCELLED},
    TurnStatus.QUEUED: {TurnStatus.RUNNING, TurnStatus.CANCELLED},
    TurnStatus.RUNNING: {
        TurnStatus.RUNNING,
        TurnStatus.SUCCEEDED,
        TurnStatus.FAILED,
        TurnStatus.WAITING,
        TurnStatus.CANCELLED,
    },
}


def is_open(status: TurnStatus) -> bool:
    return status in _TRANSITIONS


def transition(current: TurnStatus, target: TurnStatus) -> TurnStatus:
    if target not in _TRANSITIONS.get(current, set()):
        raise ValueError(f"illegal transition: {current} -> {target}")
    return target


@dataclass(frozen=True)
class Turn:
    id: str
    session: str
    thread: str
    request_id: str
    status: TurnStatus
    runs: int
    created_at: float
    updated_at: float
    wait: dict[str, Any] | None = None
    error: dict[str, str] | None = None


@dataclass(frozen=True)
class Event:
    id: int
    session: str
    thread: str
    turn: str | None
    type: str
    at: float
    data: dict[str, Any]


@dataclass(frozen=True)
class Snapshot:
    cursor: int
    messages: list[Message]
    turns: list[Turn]
    interactions: list[dict[str, Any]]
    tool_runs: list[dict[str, Any]]
    refused: list[dict[str, str]]


class Clock(Protocol):
    def now(self) -> float: ...


class Fenced(ValueError):
    """Another run owns this turn or its lease has expired."""


class Stopped(Exception):
    """The owner cancelled this turn at a commit boundary."""


class TurnClosed(Exception):
    pass


class InteractionAlreadyAnswered(Exception):
    pass


@dataclass(frozen=True)
class Approval:
    policy: Literal["always", "tainted"]
    expires_at: float | None = None
    # What an opaque argument refers to, in words the owner can check.
    target: str | None = None


type Decision = Literal["allow", "deny"] | Approval


class Gate(Protocol):
    def decide(
        self, call: ToolCall, turn: Turn, history: Sequence[Event]
    ) -> Decision: ...


class Store(Protocol):
    async def renew(self, turn: Turn) -> None: ...
    def holds(self, turn: Turn) -> bool:
        """Whether this process's lease on the run is unexpired by its own clock."""
        ...

    async def release(self, turn: Turn) -> None: ...
    async def control(
        self, turn_id: str, request_id: str, kind: str, text: str | None
    ) -> dict[str, Any]: ...
    async def inbox(self, turn: Turn, *, if_empty: Records = ()) -> bool: ...
    async def respond(
        self, interaction: str, request_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def resolve(self, turn: Turn, call: ToolCall) -> bool: ...
    async def accept_turn(
        self, session: str, thread: str, request_id: str, text: str
    ) -> tuple[Turn, bool]: ...
    async def start_run(self, turn_id: str) -> Turn | None: ...
    async def commit_reply(
        self, turn: Turn, content: list[Block], calls: Sequence[ToolCall] = ()
    ) -> bool: ...
    async def tool_calls(self, turn: Turn) -> list[ToolCall]: ...
    async def mark(
        self,
        turn: Turn,
        call: ToolCall,
        state: ToolState,
        result: ToolOutcome | None = None,
        *,
        approval: Approval | None = None,
    ) -> None: ...
    async def apply(
        self, turn: Turn
    ) -> Literal["tool.applied", "turn.waiting"] | None: ...
    async def record(self, turn: Turn, kind: str, data: dict[str, Any]) -> None: ...
    async def park(self, turn: Turn, on: str, deadline: float) -> bool:
        """Make a turn with no outstanding tool calls wait for a signal on `on`.

        Raises ValueError if tool calls are outstanding. Returns False, parking
        nothing, if a signal committed since the run last looked.
        """
        ...

    async def wake(self, on: str) -> list[str]:
        """Mark turns parked on `on` ready and tell running ones to look again."""
        ...

    async def fail_turn(self, turn: Turn, code: str, message: str) -> None: ...
    async def open_turns(self) -> list[Turn]: ...
    async def thread_events(self, session: str, thread: str) -> list[Event]: ...
    async def events_after(self, session: str, after: int) -> list[Event]: ...
    async def snapshot(self, session: str) -> Snapshot: ...


class Run(Protocol):
    @property
    def turn(self) -> Turn: ...
    @property
    def number(self) -> int: ...
    def history(self) -> Sequence[Event]: ...
    async def preview(self, seq: int, text: str) -> None: ...
    @property
    def finished(self) -> bool: ...
    async def record(self, kind: str, data: dict[str, Any]) -> None: ...
    async def refresh(self) -> None:
        """Re-read the thread, so history() includes this run's own records."""
        ...

    async def inbox(self, *, if_empty: Records = ()) -> bool:
        """Consume pending messages, or record if_empty atomically if none arrived."""
        ...

    async def settle(self) -> None: ...
    async def reply(self, content: list[Block]) -> None: ...
    async def wait(self, on: str, deadline: float) -> bool:
        """Park with no tool calls until Runtime.signal(on) or the deadline.

        Returns False, parking nothing, if any signal was raised since this run
        last looked; re-check, then call again.
        """
        ...

    async def fail(self, code: str, message: str) -> None: ...


class Agent(Protocol):
    async def run(self, run: Run) -> None: ...


@dataclass(frozen=True)
class Delta:
    turn: str
    run: int
    seq: int
    text: str


class Replay(StrEnum):
    SAFE = "safe"
    QUERY = "query"
    NEVER = "never"


class ToolState(StrEnum):
    PENDING = "PENDING"
    WAITING = "WAITING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RUNNING = "RUNNING"
    UNKNOWN = "UNKNOWN"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    DENIED = "DENIED"


_TOOL_TRANSITIONS = {
    ToolState.PENDING: {
        ToolState.RUNNING,
        ToolState.DENIED,
        ToolState.AWAITING_APPROVAL,
    },
    ToolState.AWAITING_APPROVAL: {ToolState.RUNNING, ToolState.DENIED},
    ToolState.RUNNING: {
        ToolState.SUCCEEDED,
        ToolState.FAILED,
        ToolState.UNKNOWN,
        ToolState.WAITING,
    },
    ToolState.WAITING: {ToolState.SUCCEEDED, ToolState.FAILED, ToolState.RUNNING},
    ToolState.UNKNOWN: {ToolState.SUCCEEDED, ToolState.FAILED, ToolState.PENDING},
}


def tool_transition(current: ToolState, target: ToolState) -> ToolState:
    if target not in _TOOL_TRANSITIONS.get(current, set()):
        raise ValueError(f"illegal tool transition: {current} -> {target}")
    return target


@dataclass(frozen=True)
class ToolCall:
    execution_id: str
    turn: str
    call_id: str
    name: str
    arguments: dict[str, Any]
    replay: Replay
    state: ToolState = ToolState.PENDING


@dataclass(frozen=True)
class ToolOutcome:
    content: str
    is_error: bool = False


@dataclass(frozen=True, kw_only=True)
class Deferred(ToolOutcome):
    content: str = ""
    kind: str
    handle: str
    prompt: dict[str, Any]


@dataclass(frozen=True, kw_only=True)
class ToolWrite(ToolOutcome):
    """Compute the final result and local changes together under the Run lease."""

    content: str = ""
    write: Callable[[sqlite3.Connection, Turn], ToolOutcome]
    # A receipt records something that already happened outside SQLite. A
    # local effect can still be stopped up to the instant its transaction wins.
    receipt: bool = False
    # Changing ownership of a live resource must wait for its in-flight actions.
    lock: asyncio.Lock | None = None


class Executor(Protocol):
    def replay(self, name: str) -> Replay: ...
    async def start(self, call: ToolCall) -> ToolOutcome: ...
    async def query(self, call: ToolCall) -> ToolOutcome | None: ...


class ResourceMissing(KeyError):
    """A command target does not exist."""


class InvalidCommand(ValueError):
    """Command data failed validation."""
