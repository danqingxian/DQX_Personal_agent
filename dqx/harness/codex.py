"""Codex as a bot's harness (COMPUTERS.md §3.3): Codex on the owner's Mac takes the place
of the model, and the turn around it stays DQX's.

Each step hands Codex what is new since the last one: messages for it and the results of
the DQX tools it asked for. Its id is the turn and the last event it covers, recorded as
`harness.step` before it is sent, so a retry or a restart asks the Mac again with the same
id and gets the Mac's recorded answer instead of a second step. The answer becomes the
model's reply: a call to a DQX tool, which the gate and the executor take like any other,
or the text that ends the turn.
"""

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from dqx.hands.remote import Work
from dqx.harness.context import group_turn
from dqx.harness.fold import unanswered
from dqx.link.relay import Offline
from dqx.link.tunnel import RemoteError
from dqx.runtime.types import Block, Clock, Event, Run, ToolState

type Data = dict[str, Any]

# The whole turn shares a deadline (COMPUTERS.md 8.5).
LIMIT = 12 * 3600.0
# How long the Mac holds one ask while Codex works, before answering "running".
WAIT = 30.0
# work.done is a hint. Reconcile by the same id if it never arrives.
RECHECK = 60.0
INTERRUPTED = (
    "这一步断在半路：Mac 上的 Codex 或电脑程序中途停了，Mac 上可能已经改了东西。"
    "没有自动重做；要接着做，再发一条消息。"
)
OFFLINE = "已到 12 小时上限，这一步没交给 Mac 上的 Codex。"
UNFINISHED = (
    "已到 12 小时上限，没能确认 Codex 的最终结果。Mac 上可能已有改动，请先检查再重试。"
)
REVOKED = "这台 Mac 的配对已撤销，无法继续。已发出的操作可能仍有结果。"
UNKNOWN_STEP = "Mac 查不到这一步的可靠记录。没有自动重做，请先核实原任务的结果。"
# A message that came while Codex waits on a DQX tool goes with that tool's result.
HELD = "收到。Codex 正等着上一步的结果，这条会和结果一起交给它。"
SILENT = "（Codex 这一步没有说话。）"
UNREADABLE = "Mac 交回的这一步看不懂，可能是 Mac 上的电脑程序和 DQX 的版本对不上。"


class Steps(Protocol):
    """What the agent needs of the Mac (`dqx.hands.remote.Mac`)."""

    def online(self) -> bool: ...

    async def get(self, id: str) -> Work: ...

    async def start(
        self, id: str, kind: str, params: dict[str, Any], wait: float
    ) -> Work: ...


class CodexAgent:
    """The Agent for a bot whose harness is `codex`."""

    def __init__(
        self,
        mac: Steps,
        device: str,
        bot: Data,
        tools: list[Data],
        *,
        clock: Clock,
        revoked: Callable[[str], bool],
        wait: float = WAIT,
        limit: float = LIMIT,
    ) -> None:
        """`bot` is the turn's queued definition and `device` the Mac it is bound to.
        `tools` are the definitions Codex may call: the bot's tools that DQX has."""
        self._mac = mac
        self._device = device
        self._clock = clock
        self._revoked = revoked
        self._bot = bot
        # Sorted and trimmed, so a step asked again has the same params.
        self._tools = sorted(
            (
                {key: tool[key] for key in ("name", "description", "input_schema")}
                for tool in tools
            ),
            key=lambda tool: tool["name"],
        )
        self._names = frozenset(tool["name"] for tool in self._tools)
        self._wait = wait
        self._limit = limit

    async def run(self, run: Run) -> None:
        turn = run.turn.id
        if not _harness_taint(run.history(), turn):
            # DQX cannot see what Codex read on the Mac (§3.5).
            await run.record("turn.tainted", {"reason": "harness"})
        steps, pending = _progress(run.history(), turn)
        while not run.finished:
            await run.settle()
            if run.finished:
                return
            if not pending:
                await run.inbox()
                if unanswered(run.history(), turn):
                    # Codex is still waiting on those calls; this one goes with them.
                    await run.reply([{"type": "text", "text": HELD}])
                    continue
                step = await self._plan(run, steps)
                if step is None:
                    return
                steps.append(step)
            work = await self._ask(run, steps, pending)
            if work is None:
                return
            await self._answer(run, work)
            pending = False

    async def _plan(self, run: Run, steps: list[Data]) -> Data | None:
        """Collect new messages without freezing an offline Mac's input."""
        after = steps[-1]["through"] if steps else 0
        covered = _covered(run.history(), run.turn.id, after, None)
        if not covered:
            await run.fail("codex_failed", "没有要交给 Codex 的内容。")
            return None
        through = covered[-1].id
        return {
            "id": f"{run.turn.id}:{through}",
            "through": through,
            "deadline": steps[0]["deadline"]
            if steps
            else run.turn.created_at + self._limit,
        }

    def _params(self, run: Run, steps: list[Data]) -> Data:
        """The last step's params, built only from committed events and the queued
        definition, so asking again sends the same bytes."""
        turn = run.turn.id
        after = steps[-2]["through"] if len(steps) > 1 else 0
        events = run.history()
        names = {
            block["id"]: block["name"]
            for event in _messages(events, turn, "assistant")
            for block in event.data["content"]
            if block["type"] == "tool_use"
        }
        messages: list[str] = []
        results: list[Data] = []
        for event in _covered(events, turn, after, steps[-1]["through"]):
            blocks = event.data["content"]
            texts = [block["text"] for block in blocks if block["type"] == "text"]
            if texts:
                messages.append("\n\n".join(texts))
            for block in blocks:
                if block["type"] == "tool_result":
                    content = block["content"]
                    results.append(
                        {
                            "id": block["tool_use_id"],
                            "name": names[block["tool_use_id"]],
                            "content": content
                            if isinstance(content, str)
                            else json.dumps(content, ensure_ascii=False),
                            "is_error": bool(block.get("is_error")),
                        }
                    )
        # A member receives the public transcript with every group message.
        # Only this turn may also see the member's unpublished tool results.
        bot = self._bot["name"]
        session, thread = run.turn.session, run.turn.thread
        key = f"{bot}:{session}:{thread}"
        if group_turn(events, turn):
            key = f"{bot}:{turn}"
        elif ":" in session or ":" in thread or len(key) > 300:
            # The two ids are opaque. A digest keeps an ambiguous or long
            # pair distinct from both a regular thread and a single turn.
            pair = json.dumps([session, thread]).encode()
            key = f"{bot}:/{hashlib.sha256(pair).hexdigest()}"
        return {
            "key": key,
            "turn": turn,
            "bot": bot,
            "persona": self._bot["persona"],
            "messages": messages,
            "results": results,
            "tools": self._tools,
        }

    async def _ask(self, run: Run, steps: list[Data], recovering: bool) -> Work | None:
        """The Mac's answer to the step once it has one; None when the turn waits for
        the Mac or has failed."""
        step = steps[-1]
        # A recorded step is always dispatched: both commit in one transaction.
        accepted = any(
            e.turn == run.turn.id
            and e.type == "harness.accepted"
            and e.data["id"] == step["id"]
            for e in run.history()
        )
        dispatched = check_log = recovering
        deadline = step["deadline"]
        while True:
            if self._revoked(self._device):
                await run.fail("codex_failed", REVOKED)
                return None
            remaining = deadline - self._clock.now()
            if remaining <= 0:
                if dispatched:
                    await run.fail("codex_failed", UNFINISHED)
                else:
                    await run.fail("computer_offline", _undelivered(run, steps))
                return None
            if self._mac.online():
                if not dispatched:
                    sent = {
                        "id": step["id"],
                        "device": self._device,
                        "deadline": deadline,
                    }
                    # Atomically freeze the input or consume a correction.
                    # Once dispatched, even a lost reply must keep the same id.
                    if await run.inbox(
                        if_empty=(("harness.step", step), ("harness.dispatched", sent))
                    ):
                        revised = await self._plan(run, steps[:-1])
                        if revised is None:
                            return None
                        step = steps[-1] = revised
                        continue
                    dispatched = True
                    continue
                querying = check_log
                try:
                    async with asyncio.timeout(remaining):
                        if querying:
                            # A result can outlive the adapter that produced it.
                            # Resend private inputs only if the Mac has no row.
                            work = await self._mac.get(step["id"])
                        else:
                            check_log = True
                            work = await self._mac.start(
                                step["id"],
                                "codex",
                                self._params(run, steps),
                                min(self._wait, remaining),
                            )
                except (Offline, TimeoutError):
                    pass
                except RemoteError as error:
                    reason = UNKNOWN_STEP if querying else str(error) or error.code
                    await run.fail("codex_failed", reason)
                    return None
                else:
                    # A request can cross the grant boundary in flight. Even
                    # tools that need no card must not start from a late reply.
                    if self._revoked(self._device) or self._clock.now() >= deadline:
                        continue
                    if work.state == "missing":
                        if accepted or not querying:
                            await run.fail("harness_interrupted", UNKNOWN_STEP)
                            return None
                        check_log = False
                        continue
                    if work.state != "running":
                        return work
                    if not accepted:
                        # A later missing row now means lost evidence, not a
                        # request we can safely send again.
                        await run.record("harness.accepted", {"id": step["id"]})
                        accepted = True
            wake = deadline
            if dispatched and self._mac.online():
                wake = min(deadline, self._clock.now() + RECHECK)
            if await run.wait(f"computer:{self._device}", wake):
                return None

    async def _answer(self, run: Run, work: Work) -> None:
        if work.state == "lost":
            await run.fail("harness_interrupted", INTERRUPTED)
            return
        outcome = work.result or {}
        if work.state != "done":
            await run.fail("codex_failed", f"Mac 上的这一步没做完（{work.state}）。")
            return
        match outcome.get("kind"), outcome.get("text"), outcome.get("message"):
            case "tool", _, _:
                await self._call(run, outcome)
            case "final", str(text), _:
                await run.reply([{"type": "text", "text": text.strip() or SILENT}])
            case "error", _, str(message):
                await run.fail("codex_failed", message)
            case _:
                # The Mac keeps this answer for the step id, so asking again is no use.
                await run.fail("codex_failed", UNREADABLE)

    async def _call(self, run: Run, outcome: Data) -> None:
        id, name, arguments = (
            outcome.get("id"),
            outcome.get("name"),
            outcome.get("arguments"),
        )
        if (
            name not in self._names
            or not isinstance(id, str)
            or not isinstance(arguments, dict)
        ):
            # The Mac forwards only the step's tools, with an id and arguments.
            await run.fail("codex_failed", UNREADABLE)
            return
        content: list[Block] = []
        if isinstance(text := outcome.get("text"), str) and text.strip():
            content.append({"type": "text", "text": text})
        # The block id is Codex's call id, so the execution id follows from it.
        content.append({"type": "tool_use", "id": id, "name": name, "input": arguments})
        await run.reply(content)


def _undelivered(run: Run, steps: list[Data]) -> str:
    # This step may carry a receipt for a side effect that already happened.
    # Only consider results since the preceding step, never an earlier success.
    after = steps[-2]["through"] if len(steps) > 1 else 0
    states = {
        e.data["state"]
        for e in run.history()
        if e.turn == run.turn.id
        and e.type == "tool.result"
        and after < e.id <= steps[-1]["through"]
    }
    if not states:
        return OFFLINE
    if states == {ToolState.DENIED}:
        return "已到 12 小时上限。刚才申请的操作没有执行，结果没能交给 Mac 上的 Codex。"
    if states == {ToolState.SUCCEEDED}:
        return "已到 12 小时上限。刚才的操作已成功，结果没能交给 Mac 上的 Codex。请不要重复操作。"
    return "已到 12 小时上限。操作结果没能交给 Mac 上的 Codex。请先核对执行记录，再决定是否重试。"


def _harness_taint(events: Sequence[Event], turn: str) -> bool:
    return any(
        e.turn == turn and e.type == "turn.tainted" and e.data["reason"] == "harness"
        for e in events
    )


def _progress(events: Sequence[Event], turn: str) -> tuple[list[Data], bool]:
    """The last recorded step needs reconciliation until its answer is committed."""
    steps: list[Data] = []
    pending = False
    for event in events:
        if event.turn != turn:
            continue
        if event.type == "harness.step":
            steps.append(event.data)
            pending = True
        elif event.type == "message.committed" and event.data["role"] == "assistant":
            pending = False
    return steps, pending


def _messages(events: Sequence[Event], turn: str, role: str) -> list[Event]:
    return [
        e
        for e in events
        if e.turn == turn and e.type == "message.committed" and e.data["role"] == role
    ]


def _covered(
    events: Sequence[Event], turn: str, after: int, through: int | None
) -> list[Event]:
    """The turn's user messages, tool results included, in (after, through]."""
    return [
        e
        for e in _messages(events, turn, "user")
        if e.id > after and (through is None or e.id <= through)
    ]
