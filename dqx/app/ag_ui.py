from dqx.runtime.types import InvalidCommand, ResourceMissing

"""Translate one durable command and its output up to the next wait or terminal."""

import json
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import asdict
from typing import Any

from dqx.runtime.runtime import Runtime
from dqx.runtime.types import Delta, Event

type Data = dict[str, Any]


def field(body: Data, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidCommand(name)
    return value


async def accept(runtime: Runtime, body: Data) -> AsyncGenerator[str]:
    session, key = field(body, "threadId"), field(body, "runId")
    if "resume" in body:
        match body["resume"]:
            case [
                {
                    "status": "resolved",
                    "interruptId": str(card),
                    "payload": dict(answer),
                }
            ]:
                history = await runtime.store.thread_events(session, "main")
                if not any(
                    e.type == "interaction.requested" and e.data["id"] == card
                    for e in history
                ):
                    raise ResourceMissing(card)
                receipt = await runtime.respond(card, key, answer)
                turn = receipt["turn"]
            case _:
                raise InvalidCommand("Expected one resolved interrupt")
    else:
        match body.get("messages"):
            case [*_, {"role": "user"} as message]:
                accepted, _ = await runtime.submit(
                    session, "main", key, field(message, "content")
                )
                turn = accepted.id
            case _:
                raise InvalidCommand("Expected a final user message")
    return stream(runtime, session, key, turn)


def message(event: Event) -> Iterator[Data]:
    for index, block in enumerate(event.data["content"]):
        mid = f"{event.id}-{index}"
        match block["type"]:
            case "text" if event.data["role"] == "assistant" and block["text"]:
                yield {
                    "type": "TEXT_MESSAGE_START",
                    "messageId": mid,
                    "role": "assistant",
                }
                yield {
                    "type": "TEXT_MESSAGE_CONTENT",
                    "messageId": mid,
                    "delta": block["text"],
                }
                yield {"type": "TEXT_MESSAGE_END", "messageId": mid}
            case "tool_use":
                call = block["id"]
                yield {
                    "type": "TOOL_CALL_START",
                    "toolCallId": call,
                    "toolCallName": block["name"],
                }
                yield {
                    "type": "TOOL_CALL_ARGS",
                    "toolCallId": call,
                    "delta": json.dumps(block["input"]),
                }
                yield {"type": "TOOL_CALL_END", "toolCallId": call}
            case "tool_result":
                yield {
                    "type": "TOOL_CALL_RESULT",
                    "toolCallId": block["tool_use_id"],
                    "messageId": mid,
                    "content": block["content"],
                    "role": "tool",
                }


def frame(**data: object) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream(
    runtime: Runtime, session: str, key: str, turn: str
) -> AsyncGenerator[str]:
    ids = {"threadId": session, "runId": key}
    yield frame(type="RUN_STARTED", **ids)
    calls: dict[str, str] = {}
    cards: dict[str, Data] = {}
    active = False
    # Earlier intents and cards give a resumed segment its correlation ids.
    async with aclosing(runtime.subscribe(session, 0)) as events:
        async for e in events:
            if e.turn != turn:
                continue
            if isinstance(e, Delta):
                if active:
                    yield frame(type="CUSTOM", name="dqx.delta", value=asdict(e))
                continue
            d = e.data
            if e.type == "tool.requested":
                calls[d["execution_id"]] = d["call_id"]
            elif e.type == "interaction.requested":
                cards[d["id"]] = {
                    "id": d["id"],
                    "reason": d["kind"],
                    "toolCallId": calls[d["execution_id"]],
                    "metadata": {"prompt": d["prompt"], "deadline": d["deadline"]},
                }
            if not active:
                active = (
                    e.type in {"turn.queued", "interaction.resolved", "signal.received"}
                    and d.get("request_id") == key
                )
                continue
            match e.type:
                case "message.committed":
                    for part in message(e):
                        yield frame(**part)
                case "turn.failed":
                    yield frame(type="RUN_ERROR", **d["error"])
                    return
                case "turn.waiting" if d["interaction"] is None:
                    # A wait for a signal has no card to answer: the turn goes on
                    # when the signal comes, so this segment stays open until then.
                    continue
                case "turn.waiting":
                    yield frame(
                        type="RUN_FINISHED",
                        **ids,
                        outcome={
                            "type": "interrupt",
                            "interrupts": [cards[d["interaction"]]],
                        },
                    )
                    return
                case "turn.succeeded" | "turn.cancelled":
                    outcome = "success" if e.type == "turn.succeeded" else "cancelled"
                    yield frame(type="RUN_FINISHED", **ids, outcome={"type": outcome})
                    return
