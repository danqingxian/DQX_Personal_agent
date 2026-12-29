from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from dqx.model.client import Model, ModelError, Reply, model_name, output_multiplier
from dqx.runtime.crash import crashpoint
from dqx.runtime.types import Event, Message, Run, Turn

from .allowance import (
    CLOSING,
    REPEATED,
    REPEATING,
    SPENT,
    Allowance,
    repeating,
    repeats,
    spent,
)
from .budget import IMAGE_LIMIT, LIMIT_HINT, fit
from .compact import compact
from .consolidate import consolidate, digest
from .context import SYSTEM, Context, build, group_turn, visible
from .fold import unanswered
from .memory import Memory, current_run, render
from .policy import (
    awaiting_owner,
    from_peer,
    notice_only,
    reason,
    reply_plan,
    shown,
    transferred,
)
from .tracing import model_span, run_span
from .usage import Rates, Usage

# Replies the client or the harness could not turn into tool intents.
_UNUSABLE = {"model_protocol", "unexpected_tool"}
# Consecutive unusable replies a Turn tolerates before it fails.
REJECTIONS = 3
_WITHHELD = " This reply cannot call tools. Answer the owner in plain text."


def rejections(events: Sequence[Event], turn: str) -> int:
    """Unusable replies since the last committed one in this Turn."""
    count = 0
    for e in events:
        if e.turn != turn:
            continue
        if e.type == "reply.rejected":
            count += 1
        elif e.type == "message.committed" and e.data["role"] == "assistant":
            count = 0
    return count


class ChatAgent:
    def __init__(
        self,
        model: Model,
        tools: list[dict[str, Any]] | Callable[[], list[dict[str, Any]]] | None = None,
        *,
        usage: Usage | None = None,
        rates: Rates | None = None,
        memory: Memory | None = None,
        budget: int | None = 32000,
        keep: int = 8000,
        skills: str = "",
        system: str = SYSTEM,
        thread_context: Callable[[Turn], Awaitable[str]] | None = None,
        checkpoint: Callable[[Run], Awaitable[str]] | None = None,
        allowance: Allowance | None = None,
    ) -> None:
        self.allowance = allowance or Allowance()
        self.call = ModelCalls(model, rates or Rates())
        self.thread_context = thread_context
        self.checkpoint = checkpoint
        self.tools = tools
        self.usage = usage
        self.memory = memory
        self.budget = budget
        self.keep = keep
        self.skills = skills
        self.system = system

    async def run(self, run: Run) -> None:
        token = current_run.set(run)
        provenance = shown.set(None)
        try:
            with run_span(run):
                await self._loop(run)
        except ModelError as exc:
            # Fail with the model's own message before the runtime gives up with a
            # general one. Both count runs since the turn last got anywhere.
            starts = 0
            for e in reversed(run.history()):
                if e.turn != run.turn.id:
                    continue
                if e.type in {"turn.waiting", "message.committed", "tool.result"}:
                    break
                starts += e.type == "turn.started"
            if exc.retryable and starts < 3:
                raise
            await run.fail(exc.code, str(exc))
        finally:
            shown.reset(provenance)
            current_run.reset(token)

    async def _loop(self, run: Run) -> None:
        if notice_only(run.history(), run.turn.id):
            # The isolated classifier already wrote the observation. Formatting
            # the same text in a second model call could lose the last paid alert.
            summary = next(
                e.data["summary"]
                for e in run.history()
                if e.turn == run.turn.id and e.type == "watch.triggered"
            )
            while not run.finished:
                await run.inbox()
                await run.reply([{"type": "text", "text": summary}])
            return
        if run.number == 1 and self.usage and await self.usage.exhausted():
            await run.fail(
                "daily_budget",
                "Daily model budget reached. Try again after midnight UTC.",
            )
            return
        if (
            self.memory
            and run.turn.session == "_maintenance"
            and run.turn.thread == "consolidate"
        ):
            await consolidate(run, self.memory, self.call)
            await run.reply([{"type": "text", "text": "Memories consolidated."}])
            return
        while not run.finished:
            await run.settle()
            if run.finished:
                return
            # A Turn waits for one thing at a time. With a call still open it is here
            # only to answer what the owner just said, and then waits on that call.
            # The desktop tools refuse on their own while the owner is using it.
            instruction = (
                await self.checkpoint(run)
                if self.checkpoint and not unanswered(run.history(), run.turn.id)
                else ""
            )
            if run.finished:
                return
            await run.inbox()
            events = visible(run.history(), run.turn.id)
            preferences = summary = ""
            peer = from_peer(events, run.turn.id)
            member = group_turn(events, run.turn.id)
            if member:
                # An earlier approved result is private until quoted publicly.
                events = [e for e in events if e.turn == run.turn.id]
            public_only = member and any(
                e.type == "turn.tainted" and e.data["reason"] in {"peer", "group"}
                for e in events
            )
            if self.memory and not public_only:
                events, summary = await compact(
                    run, events, self.memory, self.call, self.budget, self.keep
                )
                preferences = await digest(self.memory)
                if not any(
                    e.turn == run.turn.id and e.type == "context.recalled"
                    for e in events
                ):
                    query = next(
                        (
                            b["text"]
                            for e in events
                            if e.turn == run.turn.id
                            and e.type == "message.committed"
                            and e.data["role"] == "user"
                            for b in e.data["content"]
                            if b["type"] == "text"
                        ),
                        "",
                    )
                    # An empty store is reproducible from the first run boundary.
                    # A memory added in another thread after a crash must not
                    # suddenly become visible to the interrupted request.
                    start = next(
                        (
                            e.id
                            for e in events
                            if e.turn == run.turn.id and e.type == "turn.started"
                        ),
                        0,
                    )
                    available = await self.memory.available(start) or any(
                        e.turn == run.turn.id
                        and e.type == "memory.flushed"
                        and e.data["count"]
                        for e in events
                    )
                    rows = await self.memory.recall(query) if available else []
                    injected = (
                        await self.thread_context(run.turn)
                        if self.thread_context
                        else ""
                    )
                    # A freshly transferred plan inherits the parent's provenance.
                    # Later summaries can include edits and other threads' observations.
                    initial = any(
                        e.turn == run.turn.id
                        and e.type == "message.committed"
                        and e.data.get("origin") == "item"
                        for e in events
                    )
                    data = {
                        "ids": [row["id"] for row in rows],
                        "text": "\n".join(filter(None, (injected, render(rows)))),
                        "external": (bool(injected) and not initial)
                        or any(row["source"]["origin"] == "external" for row in rows),
                    }
                    if available or injected:
                        await run.record("context.recalled", data)
                        crashpoint("context.recalled")
                        # run.history is refreshed at tool boundaries. Fold the committed
                        # snapshot for the very first request, including an empty recall.
                        history = await self.memory.store.thread_events(
                            run.turn.session, run.turn.thread
                        )
                        (snapshot,) = [
                            e
                            for e in history
                            if e.turn == run.turn.id and e.type == "context.recalled"
                        ]
                        events = [*events, snapshot]
            cause = reason(events)
            shown.set((run.turn.id, cause is not None))
            if cause and not any(
                e.type == "turn.tainted" and e.turn == run.turn.id for e in events
            ):
                await run.record("turn.tainted", {"reason": cause})
            waiting = awaiting_owner(events, run.turn.id)
            if plan := reply_plan(events, run.turn.id):
                # Authoritative receipts for an approval must survive model outages
                # and cannot be extended by another proposed tool call.
                outcome = next(
                    (
                        e.data
                        for e in events
                        if e.turn == run.turn.id
                        and e.type == "tool.result"
                        and e.data["execution_id"] == plan
                    ),
                    None,
                )
                if waiting:
                    answer = "这项变更还没生效。请核对卡片里的内容，点「批准」才会执行。文字回复不会批准或修改它。要换条件，请先拒绝这张卡，再告诉我新要求。"
                elif outcome and outcome["state"] == "SUCCEEDED":
                    answer = outcome["result"]["content"]
                elif outcome and outcome["state"] == "DENIED":
                    answer = "没有执行这次变更。之前已经生效的安排保持原样。"
                else:
                    answer = "这次变更没有生效。请核对工具结果中的原因。"
                await run.reply([{"type": "text", "text": answer}])
                continue
            offered = (
                None
                if peer
                or transferred(events, run.turn.id)
                or waiting
                or notice_only(events, run.turn.id)
                else self.tools()
                if callable(self.tools)
                else self.tools
            )
            ending, note = await self._limits(run, events, bool(offered))
            context = build(
                events,
                run.turn.id,
                offered,
                # Without schemas a model can still write its tool syntax as
                # prose; DeepSeek then leaks provider markup the client rejects.
                system=self.system
                + instruction
                + (_WITHHELD if self.tools and not offered else ""),
                clock=self.thread_context is not None,
                digest=preferences,
                skills="" if public_only else self.skills,
                summary=summary,
                ending=ending,
                note=note,
            )
            try:
                reply = await self._answer(run, context)
            except ModelError as exc:
                if exc.code not in _UNUSABLE:
                    raise
                await self._reject(run, exc, bool(context.tools))
                continue
            if reply.stop_reason == "max_tokens":
                await run.reply(
                    [
                        *reply.content,
                        {"type": "text", "text": "\n[已达到输出上限，回答被截断。]"},
                    ]
                )
            else:
                await run.reply(reply.content)

    async def _limits(
        self, run: Run, events: Sequence[Event], working: bool
    ) -> tuple[str, str]:
        """Why the tool phase ends here, if it does, else a word of warning."""
        if not working:
            return "", ""
        used = await spent(run.history(), run.turn, self.allowance)
        count = repeats(events, run.turn.id)
        again = repeating(count)
        if "spent" not in (used.stage, again):
            warnings = [CLOSING] if used.stage else []
            if again:
                warnings.append(REPEATING.format(count=count))
            return "", "\n".join(warnings)
        by = used.by if used.stage == "spent" else "repeated"
        if not any(
            e.type == "turn.limited" and e.turn == run.turn.id for e in run.history()
        ):
            await run.record(
                "turn.limited",
                {
                    "by": by,
                    "cost_usd": used.usd,
                    "limit_usd": self.allowance.usd,
                    "replies": used.replies,
                    "limit_replies": self.allowance.replies,
                },
            )
            crashpoint("turn.limited")
            await run.refresh()
        return REPEATED if by == "repeated" else SPENT, ""

    async def _answer(self, run: Run, context: Context) -> Reply:
        """One reply that can be committed as it stands, or the ModelError saying why not."""
        reply = await self.call(run, context.system, context.messages, context.tools)
        if (
            not context.tools
            and any(b["type"] == "tool_use" for b in reply.content)
            and self.tools
        ):
            raise ModelError(
                "当前不能继续调用工具，请核对已经取得的结果。",
                retryable=False,
                code="unexpected_tool",
            )
        if reply.stop_reason == "max_tokens" and any(
            b["type"] == "tool_use" for b in reply.content
        ):
            token = output_multiplier.set(2)
            try:
                reply = await self.call(
                    run, context.system, context.messages, context.tools
                )
            finally:
                output_multiplier.reset(token)
            if reply.stop_reason == "max_tokens" and any(
                b["type"] == "tool_use" for b in reply.content
            ):
                raise ModelError(
                    "Tool arguments truncated twice",
                    retryable=False,
                    code="tool_truncated",
                )
        return reply

    async def _reject(self, run: Run, exc: ModelError, offered: bool) -> None:
        """Record a reply that cannot become tool intents, so the model answers again.

        Nothing in it runs. Resending the same request reproduces the same
        reply, so the next one carries a correction (see fold). Past the
        limit the Turn fails with the original code, as it did before.
        """
        if rejections(run.history(), run.turn.id) >= REJECTIONS:
            raise ModelError(str(exc), retryable=False, code=exc.code)
        await run.record(
            "reply.rejected", {"code": exc.code, "reason": str(exc), "tools": offered}
        )
        crashpoint("reply.rejected")
        await run.refresh()


class ModelCalls:
    """Meter every request, including internal calls and failed streams."""

    def __init__(self, model: Model, rates: Rates) -> None:
        self.model = model
        self.model_name = model_name(model)
        self.rates = rates

    async def __call__(
        self,
        run: Run,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        preview: bool = True,
    ) -> Reply:
        name = self.model_name
        if tools:
            tools = sorted(tools, key=lambda tool: tool["name"])
        messages, sizes = fit(system, messages, tools)
        if (
            sizes["text_bytes"] > sizes["limit_bytes"]
            or sizes["image_bytes"] > IMAGE_LIMIT
        ):
            await run.record("context.rejected", sizes)
            raise ModelError(LIMIT_HINT, retryable=False, code="context_limit")
        with model_span(name) as span:
            reply = None
            seq = 0
            try:
                async for part in self.model.stream(system, messages, tools):
                    if isinstance(part, Reply):
                        reply = part
                    elif preview:
                        await run.preview(seq, part)
                        seq += 1
                if reply is None:
                    raise ModelError("Missing final reply")
            except ModelError as exc:
                data = self.rates.charge(name, exc.usage) | {
                    "context": sizes,
                    "failed": True,
                    "usage_unknown": not {"input_tokens", "output_tokens"}
                    <= exc.usage.keys(),
                }
                if not preview:
                    data["internal"] = True
                await run.record("model.called", data)
                raise
            data = self.rates.charge(name, reply.usage) | {"context": sizes}
            if reply.stop_reason == "max_tokens":
                data["failed"] = True
            if not preview:
                data["internal"] = True
            span.set_attribute("gen_ai.usage.input_tokens", data["input_tokens"])
            span.set_attribute("gen_ai.usage.output_tokens", data["output_tokens"])
            await run.record("model.called", data)
            return reply
