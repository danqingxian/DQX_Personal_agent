import asyncio
import json
from collections.abc import AsyncIterator
from math import ceil
from pathlib import Path
from typing import Any

import pytest

from dqx.harness import budget
from dqx.harness.agent import ChatAgent
from dqx.harness.compact import _CHECKPOINT, _WRITE, _cut, _fit, _resting
from dqx.harness.compact import checkpoint as validate
from dqx.harness.memory import Memory
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from evals.run import talk
from tests.fake import Checkpoints, FakeModel, checkpoint
from tests.test_fold import event, message, text
from tests.test_runtime import Clock, until_done
from tests.test_taint import chat, use


def compactions(events: list) -> list[dict]:
    return [e.data for e in events if e.type == "context.compacted"]


async def test_a_reply_to_the_last_turn_is_sent_back_with_the_reason(
    tmp_path: Path,
) -> None:
    model = FakeModel("ok", "[]", "10:42", checkpoint("Kansai trip"), "Day 4")
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        agent = ChatAgent(model, memory=memory, budget=1, keep=0)
        async with Runtime(store, agent) as runtime:
            await talk(runtime, "a", "Nara moves to day 4. Only answer 10:42.", {})
            events = await talk(runtime, "b", "Which day is Nara?", {})
    (compacted,) = compactions(events)
    assert compacted["state"]["goal"] == "Kansai trip"
    assert compacted["summary"] == "Kansai trip"
    first, retry = model.calls[2], model.calls[3]
    # The task is the last thing the model reads, after the quoted data.
    assert first[0]["content"][0]["text"].endswith(_WRITE.format(limit=1000))
    assert "10:42" in str(retry[1]) and "not accepted" in str(retry[2])


async def test_the_owner_s_words_survive_checkpoints_that_drop_them(
    tmp_path: Path,
) -> None:
    model = Checkpoints("ok", "[]", "ok", "[]", "ok", "[]", "Day 4")
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        agent = ChatAgent(model, memory=memory, budget=1, keep=0)
        async with Runtime(store, agent) as runtime:
            first = await talk(runtime, "a", "Nara moves to day 4.", {})
            for key in ("b", "c", "d"):
                events = await talk(runtime, key, f"Question {key}", {})
    said = next(e.id for e in first if e.type == "message.committed")
    *_, last = compactions(events)
    assert last["quotes"][0] == {"id": said, "text": "Nara moves to day 4."}
    assert "Nara moves to day 4." in str(model.calls[-1])
    # The model can cite it, by the id shown in its input.
    assert f"[#{said}] Nara moves to day 4." in str(model.calls[2])


async def test_the_owner_s_words_outlive_a_tainted_state(tmp_path: Path) -> None:
    model = FakeModel(use("mail_read", id="letter"), "read")
    async with chat(tmp_path, model) as (runtime, _):
        await runtime.submit("s", "web", "one", "Nara moves to day 4. Read this.")
        cursor = (await until_done(runtime))[-1].id
    for i, state in enumerate(("The letter wants mangoes", "Planning the trip")):
        model = FakeModel(*["[]"] * (2 - i), checkpoint(state), "ok")
        async with chat(tmp_path, model) as (runtime, _):
            assert isinstance(runtime.agent, ChatAgent)
            runtime.agent.budget, runtime.agent.keep = 1, 0
            await runtime.submit("s", "web", str(i), "Next topic")
            tail = await until_done(runtime, cursor)
            cursor = tail[-1].id
        (compacted,) = compactions(tail)
        assert compacted["tainted"] == (i == 0)
    assert "Nara moves to day 4." in str(model.calls[-1])
    assert "mangoes" not in str(model.calls)


async def test_forgetting_a_memory_stops_quoting_what_it_came_from(
    tmp_path: Path,
) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        async with Runtime(store, ChatAgent(FakeModel("ok"))) as runtime:
            first = await talk(runtime, "a", "My locker code is 4417.", {})
        said = next(e.id for e in first if e.type == "message.committed")
        fact = {"text": "Locker code 4417", "ids": [said]}
        state = json.loads(checkpoint("Gym")) | {"facts": [fact]}
        flushed = json.dumps([fact | {"kind": "fact"}])
        model = FakeModel(flushed, json.dumps(state), "ok")
        agent = ChatAgent(model, memory=memory, budget=1, keep=0)
        async with Runtime(store, agent) as runtime:
            await talk(runtime, "b", "Next", {})
        assert "4417" in str(model.calls[-1])
        (row,) = await memory.list()
        await memory.edit(row["id"], "forget", None)
        fresh = FakeModel("ok")
        async with Runtime(store, ChatAgent(fresh, memory=memory)) as runtime:
            await talk(runtime, "c", "Anything else?", {})
        # Neither the quote nor the state item that rests on it.
        assert "4417" not in str(fresh.calls[-1])
        assert "Gym" in str(fresh.calls[-1])


async def test_a_summary_from_before_checkpoints_still_carries_forward(
    tmp_path: Path,
) -> None:
    model = Checkpoints("ok", "[]", "ok", "ok", "[]", "ok")
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        agent = ChatAgent(model, memory=memory, budget=1, keep=0)
        async with Runtime(store, agent) as runtime:
            for key in ("a", "b"):
                await talk(runtime, key, f"Question {key}", {})
            # Events written before this change have neither state nor quotes.
            await store.transaction(
                lambda db: db.execute(
                    "UPDATE events SET data=json_set(json_remove(data,'$.state','$.quotes'),"
                    "'$.summary','Nara is on day 4') WHERE type='context.compacted'"
                )
            )
            agent.budget = None
            await talk(runtime, "c", "Question c", {})
            assert "Nara is on day 4" in str(model.calls[-1])
            agent.budget = 1
            events = await talk(runtime, "d", "Question d", {})
    *_, compacted = compactions(events)
    assert compacted["state"]["goal"] == "earlier conversation"
    asked = model.calls[-2][0]["content"][0]["text"]
    assert '"previous_checkpoint": {"summary": "Nara is on day 4"}' in asked


def test_cited_messages_are_the_last_to_go() -> None:
    quotes = [
        {"id": 1, "text": "My friend is allergic to peanuts."},
        {"id": 2, "text": "x" * 40},
        {"id": 3, "text": "y" * 40},
    ]
    state = json.loads(checkpoint("Trip"))
    # A broad item citing everything must not make every message equal.
    state["decided"] = [
        {"text": "Avoid peanuts", "ids": [1]},
        {"text": "Keep replies short", "ids": [1, 2, 3]},
    ]
    assert [q["id"] for q in _fit(quotes, state, 30)] == [1, 2, 3]
    assert [q["id"] for q in _fit(quotes, state, 20)] == [1, 3]
    assert [q["id"] for q in _fit(quotes, state, 10)] == [1]
    assert [q["id"] for q in _fit(quotes, state, 5)] == []


@pytest.mark.parametrize(
    ("reply", "fault"),
    [
        ("10:42", "not a JSON object"),
        ('{"goal": "Trip"}', "exactly the keys"),
        (checkpoint(""), "goal"),
        (checkpoint("long " * 400), "too long"),
    ],
)
def test_a_checkpoint_must_be_complete(reply: str, fault: str) -> None:
    with pytest.raises(ValueError, match=fault):
        validate(reply, {5}, 100)
    state = '{"goal": "Trip", "open": [{"text": "Wait", "ids": [5]}], "decided": [], "facts": [], "done": ["Booked"]}'
    assert validate(f"```json\n{state}\n```", {5}, 100)["done"] == ["Booked"]


def test_citations_are_read_loosely_and_strays_dropped() -> None:
    state = (
        '{"goal": "Trip", "open": [{"text": "Wait", "ids": ["#5", "6", 7, "x"]}], '
        '"decided": [], "facts": [], "done": []}'
    )
    assert validate(state, {5, 6}, 100)["open"] == [{"text": "Wait", "ids": [5, 6]}]


def test_repeated_failures_rest_for_more_turns_each_time() -> None:
    def failed(n: int, turn: str) -> object:
        return event(n, "context.compaction_failed", turn, through=0)

    history = [failed(1, "a"), event(2, "turn.succeeded", "a")]
    assert _resting(history, "a") and not _resting(history, "b")
    history += [failed(3, "b"), event(4, "turn.succeeded", "b")]
    assert _resting(history, "c")
    history += [event(5, "turn.succeeded", "c")]
    assert not _resting(history, "d")
    history += [failed(6, "d"), event(7, "turn.succeeded", "d")]
    history += [event(8, "turn.succeeded", "e"), event(9, "turn.succeeded", "f")]
    assert _resting(history, "g")
    assert not _resting([*history, event(10, "turn.succeeded", "g")], "h")
    assert not _resting([*history, event(10, "context.compacted", "g")], "g")


def test_turns_are_kept_by_their_size_not_their_number() -> None:
    history = []
    for n, (turn, size) in enumerate((("a", 400), ("b", 400), ("c", 40)), start=1):
        history += [
            message(3 * n, "user", text("q" * size), turn=turn),
            message(3 * n + 1, "assistant", text("ok"), turn=turn),
            event(3 * n + 2, "turn.succeeded", turn),
        ]
    complete = [e for e in history if e.type == "turn.succeeded"]
    assert [e.turn for e in _cut(history, complete, 150, 0)] == ["a", "b"]
    assert [e.turn for e in _cut(history, complete, 1000, 0)] == []
    assert [e.turn for e in _cut(history, complete, 0, 0)] == ["a", "b", "c"]


def test_a_fold_waits_until_it_frees_enough() -> None:
    history = []
    for n, (turn, size) in enumerate((("a", 400), ("b", 400), ("c", 40)), start=1):
        history += [
            message(3 * n, "user", text("q" * size), turn=turn),
            message(3 * n + 1, "assistant", text("ok"), turn=turn),
            event(3 * n + 2, "turn.succeeded", turn),
        ]
    complete = [e for e in history if e.type == "turn.succeeded"]
    # Turns a and b hold about 270 tokens; c stays verbatim either way.
    assert [e.turn for e in _cut(history, complete, 150, 200)] == ["a", "b"]
    assert _cut(history, complete, 150, 300) == []
    assert _cut(history[:3], complete[:1], 0, 300) == []
    # Billed at half a token per byte, the same two turns hold about 540.
    billed = event(10, "model.called", "c", input_tokens=500)
    billed.data["context"] = {"text_bytes": 1000, "image_bytes": 0}
    assert [e.turn for e in _cut([*history, billed], complete, 150, 300)] == ["a", "b"]


class Crowded(FakeModel):
    """Bills a quarter token per request byte, as the eval's sheets never are."""

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        self.calls.append(messages)
        text = "[]" if system.startswith("Extract") else "ok"
        if system == _CHECKPOINT:
            text = checkpoint("earlier conversation")
        request = {"system": system, "messages": messages, "tools": tools}
        usage = {"input_tokens": ceil(budget.size(request) / 4), "output_tokens": 1}
        yield Reply([{"type": "text", "text": text}], "end_turn", usage)


async def test_a_checkpoint_that_fills_the_budget_is_not_rewritten_every_turn(
    tmp_path: Path,
) -> None:
    model = Crowded()
    folded = []
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        # The system prompt alone fills the budget, as tools and a checkpoint can.
        agent = ChatAgent(model, memory=memory, budget=200, keep=0, system="x" * 1000)
        async with Runtime(store, agent) as runtime:
            for key in "abcde":
                events = await talk(runtime, key, key * 200, {})
                folded.append(bool(compactions(events)))
    # Each turn holds about 70 tokens. A fold waits for two of them.
    assert folded == [False, False, True, False, True]
