from dqx.harness.fold import fold
from dqx.runtime.types import Block, Event


def event(n: int, kind: str, turn: str = "a", **data: object) -> Event:
    return Event(n, "s", "t", turn, kind, float(n), data)


def message(n: int, role: str, *blocks: Block, turn: str = "a") -> Event:
    return event(n, "message.committed", turn, role=role, content=list(blocks))


def use(call: str) -> Block:
    return {"type": "tool_use", "name": "lookup", "id": call, "input": {}}


def text(value: str) -> Block:
    return {"type": "text", "text": value}


def result(call: str, value: str) -> Block:
    return {
        "type": "tool_result",
        "tool_use_id": call,
        "content": value,
        "is_error": False,
    }


def test_steer_pairs_pending_call_before_text_then_delivers_real_result_as_text() -> (
    None
):
    history = [
        message(1, "user", text("start")),
        message(2, "user", text("later"), turn="b"),
        message(3, "assistant", use("mail")),
        event(4, "tool.requested", call_id="mail", execution_id="m"),
    ]
    assert fold(history, "a") == [history[0].data, history[2].data]

    steer = message(5, "user", text("status?"))
    history.append(steer)
    preview = fold(history, "a")
    pending, question = preview[-1]["content"]
    assert pending["type"] == "tool_result" and pending["tool_use_id"] == "mail"
    assert "approval" in pending["content"] and "not run" in pending["content"]
    assert question == text("status?")
    assert steer.data["content"] == [question]

    history.extend(
        [
            message(6, "assistant", text("awaiting approval")),
            event(
                7,
                "tool.result",
                execution_id="m",
                result={"content": "sent", "is_error": False},
            ),
            message(8, "user", result("mail", "sent")),
        ]
    )
    resumed = fold(history, "a")
    assert resumed[:-2] == preview
    assert resumed[-1]["role"] == "user"
    (update,) = resumed[-1]["content"]
    assert (
        update["type"] == "text"
        and "mail" in update["text"]
        and "sent" in update["text"]
    )
    assert fold(history, "b") == [*resumed, history[1].data]


def test_mixed_outcomes_keep_call_order_and_do_not_repeat_known_result() -> None:
    history = [
        message(1, "user", text("start")),
        message(2, "assistant", use("one"), use("two")),
        event(3, "tool.requested", call_id="one", execution_id="x"),
        event(4, "tool.requested", call_id="two", execution_id="y"),
        event(
            5,
            "tool.result",
            execution_id="y",
            result={"content": "found", "is_error": False},
        ),
        event(6, "tool.unknown", execution_id="x"),
        message(7, "user", text("status?")),
        message(8, "assistant", text("checking")),
        event(
            9,
            "tool.result",
            execution_id="x",
            result={"content": "confirmed", "is_error": False},
        ),
        message(10, "user", result("one", "confirmed"), result("two", "found")),
    ]
    messages = fold(history, "a")
    uncertain, known, question = messages[2]["content"]
    assert uncertain["tool_use_id"] == "one"
    assert "unknown" in uncertain["content"] and "not run" not in uncertain["content"]
    assert known == result("two", "found")
    assert question == text("status?")
    (update,) = messages[-1]["content"]
    assert "confirmed" in update["text"] and "found" not in update["text"]


def test_cancelled_result_is_not_applied_to_next_turn() -> None:
    history = [
        message(1, "user", text("start")),
        message(2, "assistant", use("one")),
        event(3, "tool.requested", call_id="one", execution_id="x"),
        event(
            4,
            "tool.result",
            execution_id="x",
            result={"content": "discarded", "is_error": False},
        ),
        event(5, "turn.cancelled"),
        message(6, "user", text("next"), turn="b"),
        message(7, "assistant", use("one"), turn="b"),
        message(8, "user", result("one", "fresh"), turn="b"),
    ]
    messages = fold(history, "b")
    assert "discarded" not in str(messages)
    (cancelled,) = messages[2]["content"]
    assert cancelled["tool_use_id"] == "one" and cancelled["is_error"]
    assert "cancelled" in cancelled["content"]
    assert messages[-1] == history[-1].data


def test_long_turn_retains_pairings_and_newest_results_without_mutating_log() -> None:
    history = [message(1, "user", text("start"))]
    for n in range(12):
        history.extend(
            [
                message(2 * n + 2, "assistant", use(str(n))),
                message(2 * n + 3, "user", result(str(n), "x" * 4096)),
            ]
        )
    msgs = fold(history, "a")
    assert len(msgs) == 25
    assert "truncated" in msgs[2]["content"][0]["content"]
    assert msgs[-1] == history[-1].data
    assert history[2].data["content"][0] == result("0", "x" * 4096)


def test_three_distinct_documents_survive_later_file_reads() -> None:
    history = [message(1, "user", text("Compare the offices for these three links"))]
    for n, city in enumerate(["Seattle", "Toronto", "Taipei"]):
        url = f"https://jobs.test/{n}"
        call = str(n)
        history.extend(
            [
                message(
                    2 + n * 3,
                    "assistant",
                    use(call) | {"name": "browser_open", "input": {"url": url}},
                ),
                event(
                    3 + n * 3,
                    "tool.requested",
                    call_id=call,
                    execution_id=call,
                    name="browser_open",
                    arguments={"url": url},
                ),
                message(4 + n * 3, "user", result(call, "body " * 1500 + city)),
            ]
        )
    for i in range(5):
        call = f"file-{i}"
        history.extend(
            [
                message(20 + i * 3, "assistant", use(call) | {"name": "read_file"}),
                event(
                    21 + i * 3,
                    "tool.requested",
                    call_id=call,
                    execution_id=call,
                    name="read_file",
                ),
                message(22 + i * 3, "user", result(call, "outline " * 500 + call)),
            ]
        )
    outputs = {
        b["tool_use_id"]: b["content"]
        for m in fold(history, "a")
        for b in m["content"]
        if b["type"] == "tool_result"
    }
    assert [outputs[str(i)].split()[-1] for i in range(3)] == [
        "Seattle",
        "Toronto",
        "Taipei",
    ]
    assert outputs["file-4"].endswith("file-4")
    assert sum(len(x) for x in outputs.values()) <= 32768 + 32 * len(outputs)

    followup = history + [
        message(41, "assistant", text("Here are the three jobs.")),
        event(42, "turn.succeeded"),
        message(43, "user", text("Recheck the first office."), turn="b"),
    ]
    assert fold(followup, "b")[:-2] == fold(history, "a")
