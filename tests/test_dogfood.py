import json
import sqlite3
from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml

from dqx.runtime.events import append
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Turn, TurnStatus
from evals.clock import Clock
from evals.from_trace import draft
from scripts.dogfood import main

NOW = datetime(2026, 12, 13, tzinfo=UTC).timestamp()
TOKEN = "private-test-only"
EMAIL = "someone+jobs" + "@example.test"
PHONE = "+65 8123 4567"
ERROR = {"code": "model_request", "message": f"busy | retry\n{TOKEN}"}
PUSH = {"id": "n", "title": "Interview", "summary": "New slot"}
PENDING = {"id": "m", "title": "Deadline", "summary": "Tomorrow"}
PRIOR = {"id": "p", "title": "Yesterday", "summary": "Reminder"}
THREADS = [
    {"id": "main", "kind": "main", "bot": "dqx"},
    {"id": "job", "kind": "item", "bot": "dqx"},
    {"id": "research", "kind": "child", "bot": "scout"},
]


def recording() -> list[Event]:
    events: list[Event] = []

    def add(age: int, turn: str | None, event_type: str, **data: object) -> None:
        thread = {"bad": "research", "retry": "job", "interrupted": "research"}.get(
            turn or "", "main"
        )
        events.append(
            Event(
                2 * len(events) + 1, "main", thread, turn, event_type, NOW - age, data
            )
        )

    def start(age: int, turn: str, run: int) -> None:
        add(
            age,
            turn,
            "turn.started",
            run=run,
            epoch=run,
            owner="worker",
            expires=NOW - age + 30,
        )

    usage = {
        "input_tokens": 100,
        "output_tokens": 8,
        "cache_read_input_tokens": 50,
        "cache_creation_input_tokens": 10,
        "cost_usd": 0.001,
    }
    add(100000, "old", "model.called", **usage)
    add(99999, "old", "turn.failed", error={"message": "ancient", "code": "old"})
    add(91000, None, "notify.delivered", **PRIOR)
    start(86420, "retry", 1)
    add(
        86410, "retry", "tool.requested", execution_id="send", name="mail", arguments={}
    )
    add(
        86405,
        "retry",
        "interaction.requested",
        id="card",
        kind="approval",
        execution_id="send",
        prompt={"name": "mail"},
    )
    add(86405, "retry", "turn.waiting", kind="approval", interaction="card")
    add(
        86360,
        "retry",
        "interaction.resolved",
        id="card",
        answer={"decision": "approve"},
    )
    start(86358, "retry", 2)
    add(86357, "retry", "tool.started", execution_id="send", state="RUNNING")
    # The worker crashed during the send. Its lease expires without a release.
    start(86328, "retry", 3)
    add(86327, "retry", "tool.unknown", execution_id="send", state="UNKNOWN")
    add(86327, "retry", "turn.waiting", kind="reconcile", interaction="check")
    add(
        86326,
        "retry",
        "interaction.resolved",
        id="check",
        answer={"decision": "happened"},
    )
    start(86326, "retry", 4)
    add(
        86326,
        "retry",
        "tool.result",
        execution_id="send",
        state="SUCCEEDED",
        result={"content": "confirmed", "is_error": False},
    )
    add(
        86325,
        "retry",
        "item.updated",
        id="a",
        title="Application",
        state={"stage": "draft"},
    )
    add(86325, "retry", "turn.succeeded")
    add(
        86320,
        None,
        "item.updated",
        id="a",
        title="Application",
        state={"stage": "applied", "waiting_for": "HR"},
    )
    start(10000, "approved", 1)
    for run, age, card in ((2, 9999, "first-mail"), (3, 9899, "second-mail")):
        add(
            age,
            "approved",
            "interaction.requested",
            id=card,
            kind="approval",
            execution_id=card,
            prompt={"name": "mail"},
        )
        add(age, "approved", "turn.waiting", kind="approval", interaction=card)
        add(
            age - 90,
            "approved",
            "interaction.resolved",
            id=card,
            answer={"decision": "approve"},
        )
        start(age - 90, "approved", run)
    add(9800, "approved", "turn.succeeded")
    add(
        8000,
        "hold",
        "interaction.requested",
        id="second",
        kind="approval",
        execution_id="apply",
        prompt={"name": "submit"},
    )
    add(8000, "hold", "turn.waiting", kind="approval", interaction="second")
    add(4600, None, "notify.feedback", id="p", reaction="ignored")
    add(500, "bad", "turn.queued", request_id="request")
    add(
        500,
        "bad",
        "message.committed",
        role="user",
        content=[{"type": "text", "text": f"Call Alice Smith at {PHONE}"}],
    )
    start(490, "bad", 1)
    add(
        480,
        "bad",
        "tool.requested",
        execution_id="one",
        name="contact",
        arguments={"to": [EMAIL], "person": "张小明", "date": "2026-12-13"},
    )
    add(480, "bad", "tool.requested", execution_id="two", name="lookup", arguments={})
    add(
        475,
        "bad",
        "tool.result",
        execution_id="two",
        state="FAILED",
        result={"content": f"not found: {EMAIL}", "is_error": True},
    )
    add(
        470,
        "bad",
        "tool.result",
        execution_id="one",
        state="DENIED",
        result={"content": "blocked by policy", "is_error": True},
    )
    add(460, "bad", "model.called", **usage)
    add(450, "bad", "turn.failed", error=ERROR)
    add(300, "change", "signal.received", kind="steer")
    add(
        290,
        "change",
        "message.committed",
        role="user",
        content=[{"type": "text", "text": "other turn"}],
    )
    add(200, "change", "turn.succeeded")
    add(100, None, "notify.delivered", **PUSH)
    add(90, None, "notify.feedback", id="n", reaction="useful")
    add(80, None, "notify.delivered", **PENDING)
    add(60, None, "model.called", **(usage | {"internal": True, "input_tokens": 300}))
    start(4, "interrupted", 1)
    add(3, "interrupted", "run.interrupted", run=1)
    start(2, "interrupted", 2)
    add(1, "interrupted", "run.interrupted", run=2)
    return events


def transport(redact: bool = False) -> httpx.MockTransport:
    events = recording()
    snapshot = {
        "cursor": events[-1].id,
        "threads": THREADS,
        "turns": [
            {
                "id": "bad",
                "thread": "research",
                "status": "FAILED",
                "error": ERROR,
                "runs": 1,
                "updated_at": NOW - 450,
            },
            {
                "id": "hold",
                "thread": "main",
                "status": "WAITING",
                "wait": {"kind": "approval"},
                "runs": 1,
                "updated_at": NOW - 8000,
            },
            {
                "id": "interrupted",
                "thread": "research",
                "status": "RUNNING",
                "runs": 2,
                "updated_at": NOW - 2,
            },
        ],
        "items": [
            {
                "id": "a",
                "title": "Application",
                "thread": "job",
                "status": "open",
                "state": {"stage": "applied", "waiting_for": "HR"},
            },
            {
                "id": "b",
                "title": "Idle",
                "thread": "idle",
                "status": "open",
                "state": {},
            },
            {"id": "c", "title": "Closed project", "status": "done"},
        ],
        "timers": [
            {"item": "a", "due_at": NOW + 300, "input": "follow up", "status": "armed"}
        ],
        "watches": [],
        "notifications": [
            PRIOR | {"reaction": "ignored"},
            PUSH | {"reaction": "useful"},
            PENDING | {"reaction": None},
        ],
    }

    def stream(after: int) -> Iterator[bytes]:
        yield b': open\n\nevent: delta\ndata: {"text":"preview"}\n\n: ping\n\n'
        for e in events:
            if e.id > after:
                yield f"id: {e.id}\nevent: event\ndata: {json.dumps(asdict(e))}\n\n".encode()
            if not after and e.id == events[4].id:
                return
        raise AssertionError("read past snapshot cursor")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(request.url)
        assert request.url.host == ("dqx.test" if redact else "localhost")
        if request.url.path == "/api/sessions/main/snapshot":
            return httpx.Response(200, json=snapshot)
        if request.url.path == "/api/sessions/main/events":
            assert request.headers["accept"] == "text/event-stream"
            after = int(request.url.params["after"])
            assert after in (0, events[4].id)
            return httpx.Response(200, content=stream(after))
        assert redact and request.url.path == "/api/memories"
        memory = {"scout": "联系人：张小明。", "shared": "My name is Alice Smith."}
        return httpx.Response(
            200, json={"memories": [{"text": memory[request.url.params["bot"]]}]}
        )

    return httpx.MockTransport(respond)


def test_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DQX_TOKEN", TOKEN)
    monkeypatch.setenv("HOME", str(tmp_path))
    main(["review"], transport=transport(), clock=lambda: NOW)
    out, err = capsys.readouterr()
    report = Path(out.strip())
    assert report.parent == tmp_path / ".dqx-dogfood/reports"
    assert report.stat().st_mode & 0o077 == 0
    text = report.read_text()
    assert TOKEN not in text + out + err
    assert "ancient" not in text and "preview" not in text
    turns, tools, items, feedback, usage, candidates = text.split("## ")[1:]
    assert "| SUCCEEDED | 3 |" in turns and "| FAILED | 1 |" in turns
    assert "| Runs | Restarts |" in turns
    assert r"bad | research | FAILED | 1 | 0 | model_request: busy \| retry" in turns
    assert "approved | main | SUCCEEDED | 3 | 0 |" in turns
    assert "retry | job | SUCCEEDED | 4 | 1 |" in turns
    assert "interrupted | research | RUNNING | 2 | 2 |" in turns
    assert "hold | main | WAITING | 1 | 0 | stuck" in turns
    assert "mail | send | UNKNOWN" in tools
    assert "contact | one | DENIED | blocked by policy" in tools
    assert "lookup | two | FAILED | not found" in tools
    assert "mail | card | approve | 45s" in tools
    assert "submit | second | pending | 8000s" in tools
    assert (
        "Application | applied | HR · timer follow up | 2026-12-13 00:05:00 UTC"
        in items
    )
    assert "Idle" in items and items.count("no next step") == 1
    assert "Closed project" not in items
    assert "Interview | New slot | useful" in feedback
    assert "Yesterday | Reminder | ignored" in feedback
    assert "Deadline | Tomorrow | pending" in feedback and "1/2 · 50.0%" in feedback
    assert "| 2 | 400 | 16 | 25.0% | 0.002" in usage
    assert "approved" not in candidates
    assert "retry | owner overrode (item edit), restart, unknown" in candidates
    assert "interrupted | restart" in candidates
    assert "bad | denied, failed" in candidates
    assert (
        "change | owner overrode (steer)" in candidates and "hold | stuck" in candidates
    )

    main(
        ["review", "--since", "1", "--out", str(tmp_path)],
        transport=transport(),
        clock=lambda: NOW,
    )
    short = Path(capsys.readouterr().out.strip()).read_text()
    assert "UNKNOWN" not in short and "| SUCCEEDED | 1 |" in short
    assert "hold | stuck" in short
    assert "Yesterday" not in short


@pytest.fixture
async def recorded_db(tmp_path: Path) -> Path:
    def record(db: sqlite3.Connection) -> None:
        for e in recording():
            if e.turn:
                turn = Turn(
                    e.turn,
                    e.session,
                    e.thread,
                    "request",
                    TurnStatus.RUNNING,
                    1,
                    e.at,
                    e.at,
                )
                append(db, turn, e.type, e.data)

    async with SQLiteStore(tmp_path, Clock(NOW)) as store:
        await store.transaction(record)
    return tmp_path


def test_export_matches_local_draft(
    recorded_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DQX_TOKEN", TOKEN)
    main(["export", "bad", "--out", str(recorded_db)], transport=transport())
    out, err = capsys.readouterr()
    path = Path(out.strip())
    assert path.stat().st_mode & 0o077 == 0
    text = path.read_text()
    assert TOKEN not in out + err + text and "other turn" not in text
    assert yaml.safe_load(text) == draft(recorded_db, "bad")


def test_redact_uses_child_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PRIVATE_DQX", TOKEN)
    main(
        [
            "--url",
            "http://dqx.test",
            "--token-env",
            "PRIVATE_DQX",
            "export",
            "bad",
            "--redact",
            "--out",
            str(tmp_path),
        ],
        transport=transport(True),
    )
    out, err = capsys.readouterr()
    text = Path(out.strip()).read_text()
    for private in (EMAIL, PHONE, "Alice", "Smith", "张小明", TOKEN):
        assert private not in text + out + err
    case = yaml.safe_load(text)
    assert case["owner"] == ["Call [NAME] at [PHONE]"]
    first, second = case["fixtures"]["replay"]
    assert first["arguments"] == {
        "to": ["[EMAIL]"],
        "person": "[NAME]",
        "date": "2026-12-13",
    }
    assert second["result"]["content"] == "not found: [EMAIL]"


@pytest.mark.parametrize("command", [["review"], ["export", "bad"]])
def test_refuse_work_tree(
    command: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DQX_TOKEN", TOKEN)
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    link = tmp_path / "linked"
    link.symlink_to(repository, target_is_directory=True)
    with pytest.raises(SystemExit):
        main([*command, "--out", str(link / "private")], transport=transport())
    assert "outside the git work tree" in capsys.readouterr().err


def test_error_does_not_echo_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DQX_TOKEN", TOKEN)
    http = httpx.MockTransport(lambda req: httpx.Response(401, text=TOKEN))
    with pytest.raises(SystemExit):
        main(["review", "--out", str(tmp_path)], transport=http)
    out, err = capsys.readouterr()
    assert "401" in err and TOKEN not in out + err
    assert not list(tmp_path.iterdir())


def test_incomplete_stream_does_not_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQX_TOKEN", TOKEN)

    def disconnect(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"cursor": 3})
        if request.url.params["after"] == "0":
            first = json.dumps(asdict(recording()[0]))
            return httpx.Response(200, text=f"id: 1\nevent: event\ndata: {first}\n\n")
        assert request.url.params["after"] == "1"
        return httpx.Response(200, text=": open\n\n")

    with pytest.raises(SystemExit, match="before the snapshot cursor"):
        main(
            ["review", "--out", str(tmp_path)],
            transport=httpx.MockTransport(disconnect),
        )
    assert not list(tmp_path.iterdir())
