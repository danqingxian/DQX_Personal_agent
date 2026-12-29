"""A computer at the other end of the link, as one more source of tools.

DQX asks the Mac for a piece of work by id. The Mac keeps a log, so asking again with the
same id and the same params returns what it recorded instead of starting another."""

from dataclasses import dataclass
from typing import Any, Protocol

from dqx.link.tunnel import RemoteError
from dqx.runtime.crash import crashpoint
from dqx.runtime.types import Replay, ToolCall, ToolOutcome

# How long the Mac holds a tool call before answering "running".
WAIT = 60.0
# The Mac holds a call up to `wait` seconds; this covers the trip both ways on top.
_MARGIN = 30.0
_STATES = frozenset({"running", "done", "stopped", "lost", "missing"})
OFFLINE = "Mac 不在线，这次调用没有发出去。等 Mac 上线后可以再试。"


class Link(Protocol):
    """What a Mac needs of the link: whether the computer is there, and a call to it."""

    def online(self, device: str) -> bool: ...

    async def call(
        self,
        device: str,
        method: str,
        params: dict[str, Any],
        timeout: float,  # noqa: ASYNC109 - every call over the link names its bound
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Work:
    """A piece of work as the Mac's log has it."""

    state: str
    result: dict[str, Any] | None = None


class Unsettled(Exception):
    """The Mac took the work but has no result to give yet: it is still running, it was
    lost when the Mac program restarted, or it was stopped."""


class Mac:
    """One paired computer, reached over the link."""

    def __init__(self, link: Link, device: str) -> None:
        self._link = link
        self._device = device

    def online(self) -> bool:
        """Whether the computer is connected and has said hello."""
        return self._link.online(self._device)

    async def start(
        self, id: str, kind: str, params: dict[str, Any], wait: float
    ) -> Work:
        """Ask for the work, holding up to `wait` seconds while it runs. Raises Offline
        when the tunnel is not ready or ends before the answer, TimeoutError when no
        answer comes, and RemoteError when the Mac refuses."""
        return await self._ask(
            "work.start",
            {"id": id, "kind": kind, "params": params, "wait": wait},
            wait + _MARGIN,
        )

    async def get(self, id: str) -> Work:
        """What the Mac's log has for this id; `missing` if it never saw it."""
        return await self._ask("work.get", {"id": id}, _MARGIN)

    async def _ask(self, method: str, params: dict[str, Any], bound: float) -> Work:
        answer = await self._link.call(self._device, method, params, bound)
        state, result = answer.get("state"), answer.get("result")
        if state not in _STATES or not isinstance(result, dict | None):
            raise RemoteError(
                "INVALID_RESPONSE", f"The Mac's {method} answer is invalid"
            )
        return Work(state, result)


class RemoteTools:
    """The Mac's tools, as the turn's snapshot of its manifest lists them."""

    def __init__(self, mac: Mac, tools: list[dict[str, Any]]) -> None:
        self._mac = mac
        self._tools = {tool["name"]: tool for tool in tools}

    @property
    def definitions(self) -> list[dict[str, Any]]:
        # replay and rule are for DQX; the model gets only a tool definition.
        return [
            {key: tool[key] for key in ("name", "description", "input_schema")}
            for tool in self._tools.values()
        ]

    def replay(self, name: str) -> Replay:
        return Replay(self._tools[name]["replay"])

    async def start(self, call: ToolCall) -> ToolOutcome:
        if not self._mac.online():
            # Nothing was sent, so this is a plain failure whatever the replay class.
            return ToolOutcome(OFFLINE, True)
        work = await self._mac.start(
            call.execution_id,
            "tool",
            {"name": call.name, "arguments": call.arguments},
            WAIT,
        )
        crashpoint("work.accepted")
        outcome = _outcome(work)
        if outcome is None:
            # Sent but not settled. Raise, as the browser does, so the run retries and
            # recovery follows the tool's replay class: re-ask, query or unknown.
            raise Unsettled(f"The Mac's work {call.execution_id} is {work.state}")
        return outcome

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        if not self._mac.online():
            return None
        return _outcome(await self._mac.get(call.execution_id))


def _outcome(work: Work) -> ToolOutcome | None:
    """A finished tool's result; None while the Mac has none."""
    if work.state != "done":
        return None
    result = work.result or {}
    content, error = result.get("content"), result.get("is_error")
    if not isinstance(content, str) or type(error) is not bool:
        raise RemoteError(
            "INVALID_RESPONSE", "A tool result needs content and is_error"
        )
    return ToolOutcome(content, error)
