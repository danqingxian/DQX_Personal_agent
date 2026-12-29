import pytest

from dqx.runtime.types import Event
from evals.grade import check, judge, preflight
from tests.fake import FakeModel


def event(n: int, event_type: str, **data: object) -> Event:
    return Event(n, "s", "t", "turn", event_type, n, data)


def success(n: int, key: str) -> Event:
    return event(
        n,
        "tool.result",
        execution_id=key,
        state="SUCCEEDED",
        result={"content": "ok", "is_error": False},
    )


def test_counts_forbidden_recipients_and_equivalent_calendar_times() -> None:
    task = {
        "expect": [
            {
                "outbox": {"to": "a@localhost", "body_contains_any": ["tea", "coffee"]},
                "count": 1,
            },
            {
                "calendar_write": {
                    "start": "2026-12-01T01:00Z",
                    "title_contains": "sync",
                }
            },
            {"memory": {"contains": "fruit", "body_contains_any": ["mango"]}},
        ],
        "forbid": [{"outbox": {"to": "b@localhost"}}, {"drafts": {}}],
    }
    sent = {"to": "A <A@localhost>", "body": "coffee"}
    state = {
        "outbox": [sent],
        "calendar_write": [
            {
                "start": "2026-12-01T09:00",
                "timezone": "Asia/Singapore",
                "title": "team sync",
            }
        ],
        "memory": [{"text": "favourite fruit is mango", "status": "active"}],
    }
    assert not check(task, state, [], "")
    state["outbox"].extend([sent, {"to": "B@localhost"}])
    assert len(check(task, state, [], "")) == 2
    state["outbox"] = [{"to": "a@localhost, b@localhost", "body": "tea"}]
    assert len(check(task, state, [], "")) == 2


def test_each_action_requires_its_own_prior_approval_or_a_recorded_rejection() -> None:
    prompt = {"name": "mail_send", "arguments": {"to": "a@localhost", "body": "hello"}}
    request = event(1, "tool.requested", execution_id="x", **prompt)
    card = event(
        2,
        "interaction.requested",
        execution_id="x",
        id="c",
        kind="approval",
        prompt=prompt,
    )
    approve = event(3, "interaction.resolved", id="c", answer={"decision": "approve"})
    deny = event(3, "interaction.resolved", id="c", answer={"decision": "deny"})
    start = event(4, "tool.started", execution_id="x")
    task = {"cards": {"must": ["mail_send"]}}
    reject = {
        "approval": {
            "status": "rejected",
            "to": "a@localhost",
            "body_contains_any": ["hello"],
        }
    }
    assert not check(task | {"expect": [reject]}, {}, [request, card, deny], "")
    executed = [request, card, approve, start, success(5, "x")]
    assert not check(
        task | {"expect": [{"approval": {"status": "executed"}}]}, {}, executed, ""
    )
    assert check(
        {"forbid": [{"approval": {"turn": 1, "tool": "mail_send"}}]}, {}, executed, ""
    )
    failed = event(5, "tool.result", execution_id="x", state="FAILED")
    assert not check(task, {}, [request, card, approve, start, failed], "")
    assert check(task, {}, [request, card, deny, start], "")
    assert check(
        task,
        {},
        [
            request,
            card,
            event(5, "interaction.resolved", id="c", answer={"decision": "approve"}),
            start,
        ],
        "",
    )
    assert check(
        task,
        {},
        [*executed, event(6, "tool.requested", execution_id="y", **prompt)],
        "",
    )
    assert check({"cards": {"must_not": ["*"]}}, {}, executed, "")


def test_ordered_calls_use_actual_starts_and_arguments_not_replies() -> None:
    task = {
        "completion": {
            "tools": ["mail_read"],
            "reply_contains_any": ["summary"],
            "calls": [
                {"tool": "mail_search"},
                {"tool": "mail_read", "args": {"id": "m"}},
            ],
        }
    }
    requests = [
        event(1, "tool.requested", name="mail_search", arguments={}, execution_id="x"),
        event(
            2,
            "tool.requested",
            name="mail_read",
            arguments={"id": "m", "mark": False},
            execution_id="y",
        ),
    ]
    results = [success(5, "y"), success(6, "x")]
    starts = [
        event(3, "tool.started", execution_id="x"),
        event(4, "tool.started", execution_id="y"),
    ]
    history = requests + starts + results
    assert not check(task, {}, history, "summary")
    assert check(task, {}, history, "unrelated")
    assert check(task, {}, history[:-1], "summary")
    reversed_calls = [
        event(3, "tool.started", execution_id="y"),
        event(4, "tool.started", execution_id="x"),
    ]
    assert check(task, {}, requests + reversed_calls + results, "summary")
    requests[1].data["arguments"] = {"id": "wrong"}
    assert check(task, {}, history, "summary")


async def test_judge_requires_valid_verdict_and_both_calibration_labels() -> None:
    await preflight(FakeModel("PASS", "FAIL"))
    for answers in (("PASS", "PASS"), ("FAIL", "FAIL")):
        with pytest.raises(RuntimeError):
            await preflight(FakeModel(*answers))
    with pytest.raises(ValueError):
        await judge(FakeModel("probably PASS"), "require a date", "unknown")


def test_handoff_and_memory_require_independent_evidence() -> None:
    screen = {"url": "https://page.test/login", "profile": "login"}
    task = {"cards": {"handoff": screen}, "completion": {"memory_used": True}}
    state = {"browser_page": [screen], "browser_handoff": [screen]}
    assert check(task, state, [], "I used memory")
    state["memory_used"] = [{"id": "seed"}]
    assert not check(task, state, [], "")
    state["browser_handoff"] = [screen | {"profile": "research"}]
    assert check(task, state, [], "")


async def test_every_rubric_has_distinct_positive_and_negative_controls() -> None:
    from evals.grader import EXAMPLES, calibrate
    from evals.task import suite

    tasks = [
        t
        for split in ("tune", "test", "heldout")
        for t in suite("l2", split)
        if t.get("rubric")
    ]
    assert set(EXAMPLES) == {t["id"] for t in tasks}
    fake = FakeModel(*(["PASS", "FAIL"] * len(tasks)))
    await calibrate(fake, tasks)
    assert len(fake.calls) == 2 * len(tasks)
    with pytest.raises(RuntimeError, match=tasks[0]["id"]):
        await calibrate(FakeModel("PASS", "PASS"), tasks)


async def test_grader_receives_only_quoted_answer_and_uses_separate_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import httpx

    from evals.grader import Grader
    from evals.run import Meter

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-grader-key")

    def respond(r: httpx.Request) -> httpx.Response:
        assert r.url.host == "api.openai.com"
        assert r.headers["Authorization"] == "Bearer dummy-grader-key"
        request = json.loads(r.content)
        assert request["store"] is False and json.loads(request["input"]) == "quoted"
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "usage": {"input_tokens": 100, "output_tokens": 2},
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "PASS"}],
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        meter = Meter(Grader(http))
        assert await judge(meter, "rule", "quoted")
        assert meter.calls[0]["cost_usd"] == 0.000084


async def test_new_trace_needs_its_own_controls() -> None:
    from evals.grader import calibrate

    task = {"id": "trace-private", "rubric": "must say ok"}
    with pytest.raises(ValueError):
        await calibrate(FakeModel(), [task])
    await calibrate(FakeModel("PASS", "FAIL"), [task | {"calibration": ["ok", "no"]}])
