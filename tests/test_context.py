import asyncio
from math import ceil
from pathlib import Path

from dqx.harness.agent import ChatAgent
from dqx.harness.budget import size
from dqx.harness.context import build, estimate, tokens_per_byte, visible
from dqx.harness.fold import model_message
from dqx.harness.memory import Memory
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.run import seed
from tests.fake import FakeModel
from tests.test_fold import event, message, result, text, use
from tests.test_runtime import Clock, until_done


async def test_new_turn_retires_deleted_recall_but_preserves_the_committed_event(
    tmp_path: Path,
) -> None:
    model = FakeModel("first reply", "second reply")
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"text": "Tea at sunset", "kind": "fact"}])
        async with Runtime(store, ChatAgent(model, memory=memory)) as runtime:
            await runtime.submit("s", "t", "1", "Tea")
            events = await until_done(runtime)
            (row,) = await memory.list()
            await memory.edit(row["id"], "delete", None)
            await runtime.submit("s", "t", "2", "More tea")
            await until_done(runtime, events[-1].id)
            (snapshot,) = [
                e
                for e in await store.thread_events("s", "t")
                if e.type == "context.recalled" and e.data["ids"]
            ]
            assert "Tea at sunset" in snapshot.data["text"]
    first, second = model.calls
    assert "Tea at sunset" in str(first)
    assert "Tea at sunset" not in str(second)
    assert "first reply" in str(second)


async def test_new_run_reuses_the_snapshot_taken_before_crash(tmp_path: Path) -> None:
    from unittest.mock import patch

    import pytest

    from dqx.runtime.runtime import Run

    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        await seed(memory, [{"text": "Tea at sunset", "kind": "fact"}])
        agent = ChatAgent(FakeModel(), memory=memory)
        runtime = Runtime(store, agent)
        head, _ = await runtime.submit("s", "t", "1", "Tea")
        active = await store.start_run(head.id)
        assert active
        run = Run(runtime, active, await store.thread_events("s", "t"))
        with (
            patch("dqx.harness.agent.crashpoint", side_effect=ConnectionError),
            pytest.raises(ConnectionError),
        ):
            await agent.run(run)
        (row,) = await memory.list()
        await memory.edit(row["id"], "delete", None)
    clock.time += 31
    model = FakeModel("ok")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model, memory=Memory(store))) as resumed,
    ):
        events = await until_done(resumed)
        assert events[-1].type == "turn.succeeded"
        assert sum(e.type == "context.recalled" for e in events) == 1
        assert "Tea at sunset" in str(model.calls[0])


def billed(text_bytes: int, image_bytes: int = 0) -> dict[str, int]:
    return {"text_bytes": text_bytes, "image_bytes": image_bytes}


def test_usage_anchor_counts_additions_but_not_a_later_queued_turn() -> None:
    history = [
        message(1, "user", text("a" * 5000)),
        event(2, "model.called", input_tokens=888, context=billed(3552)),
        message(3, "user", text("future" * 5000), turn="b"),
        message(4, "assistant", text("added")),
    ]
    added = estimate([history[-1]])
    history[-1].data["origin"] = None
    assert estimate(visible(history, "a")) == 888 + added


def test_later_messages_are_counted_at_the_rate_the_provider_last_billed() -> None:
    later = message(5, "user", text("新的排片表 7/14 10:30 银杏厅" * 20))
    history = [
        message(1, "user", text("a" * 5000)),
        event(2, "model.called", input_tokens=500, context=billed(1000)),
        event(3, "model.called", input_tokens=10, context=billed(9000), internal=True),
        event(4, "model.called", input_tokens=900, context=billed(1000, 4096)),
    ]
    # An internal call is not the anchor; a request with an image says nothing about text.
    assert tokens_per_byte(history[:3]) == 0.5
    assert tokens_per_byte(history) == 0.25
    assert tokens_per_byte(history[:1]) == 0.25
    later_bytes = size(model_message(later))
    assert estimate([later]) == ceil(later_bytes / 4)
    assert estimate([*history[:2], later]) == 500 + ceil(later_bytes / 2)


def test_compaction_cut_is_by_completed_turn_even_if_next_input_was_queued() -> None:
    from dqx.harness.context import window

    earlier = message(1, "user", text("old"))
    queued = message(2, "user", text("keep me"), turn="b")
    current = message(6, "user", text("new"), turn="c")
    history = [
        earlier,
        queued,
        message(3, "assistant", text("old answer")),
        event(4, "turn.succeeded"),
        event(5, "turn.succeeded", turn="b"),
        current,
        event(
            7,
            "context.compacted",
            turn="c",
            through=4,
            summary="older notes",
            tainted=False,
        ),
    ]
    retained, summary = window(history)
    assert summary and summary["summary"] == "older notes"
    assert build(retained, "c").messages == [queued.data, current.data]


async def test_empty_recall_stays_empty_after_a_concurrent_insert(
    tmp_path: Path,
) -> None:
    clock = Clock()
    async with SQLiteStore(tmp_path, clock) as store:
        memory = Memory(store)
        await memory.setup()
        head, _ = await store.accept_turn("s", "t", "1", "tea")
        assert await store.start_run(head.id)
        # The first process died without committing a reply.
        other, _ = await store.accept_turn("other", "t", "2", "new")
        turn = await store.start_run(other.id)
        assert turn
        from dqx.runtime.runtime import Run

        await memory.remember(
            Run(
                Runtime(store, ChatAgent(FakeModel())),
                turn,
                await store.thread_events("other", "t"),
            ),
            "later",
            "fact",
            "tea after restart",
        )
        await store.commit_reply(turn, [{"type": "text", "text": "ok"}])
    clock.time += 31
    model = FakeModel("ok")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, clock) as store,
        Runtime(store, ChatAgent(model, memory=Memory(store))) as runtime,
    ):
        events = await until_done(runtime)
        assert events[-1].type == "turn.succeeded"
        assert "tea after restart" not in str(model.calls)
        assert not any(e.type == "context.recalled" for e in events)


def test_only_unchanged_repeated_local_reads_stop_the_loop() -> None:
    history = [message(1, "user", text("find my profile"))]
    tools = [{"name": "read_file"}]
    for i, value in enumerate(["absent", "absent", "absent", "new file"]):
        call = str(i)
        history.extend(
            [
                message(
                    2 + i * 3,
                    "assistant",
                    use(call) | {"name": "read_file", "input": {"path": "profile"}},
                ),
                event(
                    3 + i * 3,
                    "tool.requested",
                    name="read_file",
                    call_id=call,
                    execution_id=call,
                    arguments={"path": "profile"},
                ),
                message(4 + i * 3, "user", result(call, value)),
            ]
        )
        assert bool(build(history, "a", tools).tools) == (i != 2)


def test_new_input_resumes_stalled_file_search() -> None:
    history = [message(1, "user", text("Just use the jobs from my links"))]
    tools = [{"name": "read_file"}]
    for i, path in enumerate(["guessed-profile", "another-guessed-path"]):
        call = str(i)
        history.extend(
            [
                message(
                    2 + i * 3,
                    "assistant",
                    use(call) | {"name": "read_file", "input": {"path": path}},
                ),
                event(
                    3 + i * 3,
                    "tool.requested",
                    name="read_file",
                    call_id=call,
                    execution_id=call,
                    arguments={"path": path},
                ),
                message(
                    4 + i * 3, "user", result(call, "missing") | {"is_error": True}
                ),
            ]
        )
    final = build(history, "a", tools)
    assert final.tools is None
    (packet,) = final.messages
    (body,) = packet["content"]
    assert body["type"] == "text"
    assert (
        "another-guessed-path" in body["text"] and "Just use the jobs" in body["text"]
    )
    history.append(
        event(
            8,
            "message.committed",
            role="user",
            origin="owner",
            content=[text("I uploaded my profile")],
        )
    )
    assert build(history, "a", tools).tools == tools


def test_request_budget_counts_encoded_bytes_and_preserves_action_and_latest_batch() -> (
    None
):
    import json

    from dqx.harness.budget import fit

    tools = [{"name": "reader", "description": "读说明"}]
    messages = [
        message(1, "user", text("不要发送")).data,
        message(2, "assistant", use("x") | {"name": "send_mail"}).data,
        message(3, "user", result("x", "receipt" * 300)).data,
        message(4, "assistant", use("y") | {"name": "read_file"}).data,
        message(5, "user", result("y", "内容" * 500)).data,
        message(6, "assistant", use("z") | {"name": "read_file"}).data,
        message(7, "user", result("z", "新结果" * 200)).data,
    ]
    fitted, sizes = fit("指令", messages, tools, limit=5200)
    actual = len(
        json.dumps(
            {"system": "指令", "messages": fitted, "tools": tools},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    )
    assert sizes["text_bytes"] == actual <= 5200
    assert sizes["masked_results"] == 1
    assert "truncated" in str(fitted[4]) and "内容" in str(messages[4])
    assert fitted[:4] == messages[:4] and fitted[5:] == messages[5:]
    assert "内容" not in str(sizes)


async def test_oversize_tool_catalog_is_rejected_before_inference(
    tmp_path: Path,
) -> None:
    model = FakeModel("should never run")
    agent = ChatAgent(model, [{"name": "large", "description": "测" * 90000}])
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, agent) as runtime,
    ):
        await runtime.submit("s", "t", "1", "hello")
        events = await until_done(runtime)
        assert events[-1].type == "turn.failed" and not model.calls
        (note,) = [e for e in events if e.type == "context.rejected"]
        assert note.data["tools_bytes"] > note.data["limit_bytes"]
        assert "测" not in str(note.data)


def test_budget_sacrifices_repeated_reads_before_unique_earlier_evidence() -> None:
    from dqx.harness.budget import fit

    messages = []
    for i, body in enumerate(["unique" * 600, "repeat" * 600, "repeat" * 600]):
        messages += [
            message(i * 2, "assistant", use(str(i)) | {"name": "read_file"}).data,
            message(i * 2 + 1, "user", result(str(i), body)).data,
        ]
    fitted, sizes = fit("", messages, None, limit=8400)
    assert sizes["duplicates_masked"] == 1
    assert fitted[1] == messages[1] and fitted[-1] == messages[-1]
    assert "truncated" in str(fitted[3])
    assert sizes["text_bytes"] <= 8400
