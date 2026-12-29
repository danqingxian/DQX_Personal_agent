import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest
from starlette.types import Message

from dqx.app.http import create_app
from dqx.harness.agent import ChatAgent
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Run
from tests.fake import FakeModel

SESSION = "/api/sessions/main"
SUBMIT = SESSION + "/threads/main/turns"
AUTH = {"Authorization": "Bearer test-only"}
BODY = {"request_id": "64d3a1d9-e754-4af0-beb0-0f427f76bc14", "input": "你好"}


class Clock:
    def now(self) -> float:
        return 123.0


@pytest.fixture
async def runtime(tmp_path: Path) -> AsyncIterator[Runtime]:
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(FakeModel("你好！"))) as instance,
    ):
        yield instance


@pytest.fixture
async def client(runtime: Runtime) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def assert_error(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status
    message = response.json()["error"]["message"]
    assert isinstance(message, str) and message
    assert response.json() == {"error": {"code": code, "message": message}}


async def test_auth_required_on_every_route(client: httpx.AsyncClient) -> None:
    async with asyncio.timeout(2):
        assert_error(await client.get(SESSION + "/snapshot"), 401, "unauthorized")
        assert_error(
            await client.get(
                SESSION + "/events", headers={"Authorization": "Bearer wrong"}
            ),
            401,
            "unauthorized",
        )
        assert_error(
            await client.post(
                SUBMIT, headers={"Authorization": "Basic test-only"}, json=BODY
            ),
            401,
            "unauthorized",
        )
    assert (await client.get(SESSION + "/snapshot", headers=AUTH)).json() == {
        "cursor": 0,
        "bots": [],
        "threads": [],
        "timeline": [],
        "compactions": [],
        "group": None,
        "messages": [],
        "turns": [],
        "interactions": [],
        "tool_runs": [],
        "refused": [],
        "items": [],
        "plans": [],
        "timers": [],
        "watches": [],
        "notifications": [],
    }


async def test_submit_retry_conflict_and_snapshot(
    client: httpx.AsyncClient, runtime: Runtime
) -> None:
    created = await client.post(SUBMIT, headers=AUTH, json=BODY)
    assert created.status_code == 201
    turn = created.json()["turn"]
    assert turn["request_id"] == BODY["request_id"]
    assert turn["session"] == turn["thread"] == "main"
    assert turn["status"] == "QUEUED" and turn["runs"] == 0
    assert turn["error"] is None
    repeated = await client.post(SUBMIT, headers=AUTH, json=BODY)
    assert repeated.status_code == 200
    assert repeated.json()["turn"]["id"] == turn["id"]
    conflict = await client.post(SUBMIT, headers=AUTH, json=BODY | {"input": "changed"})
    assert_error(conflict, 409, "request_id_conflict")

    async with asyncio.timeout(2), aclosing(runtime.subscribe("main", 0)) as stream:
        async for frame in stream:
            if isinstance(frame, Event) and frame.type == "turn.succeeded":
                break
        else:
            pytest.fail("turn did not succeed")
    response = await client.get(SESSION + "/snapshot", headers=AUTH)
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["cursor"] == frame.id
    assert snapshot["turns"] == []
    user, assistant = snapshot["messages"]
    assert user["turn"] == assistant["turn"] == turn["id"]
    assert user["id"] < assistant["id"] < frame.id
    assert (user["role"], assistant["role"]) == ("user", "assistant")
    assert assistant["content"] == [{"type": "text", "text": "你好！"}]


async def test_failed_turn_error_in_snapshot_and_submit_retry(
    client: httpx.AsyncClient, runtime: Runtime
) -> None:
    class Failing:
        async def run(self, run: Run) -> None:
            await run.fail("unavailable", "Try again later")

    runtime.agent = Failing()
    async with asyncio.timeout(2), aclosing(runtime.subscribe("main", 0)) as stream:
        await client.post(SUBMIT, headers=AUTH, json=BODY)
        async for frame in stream:
            if isinstance(frame, Event) and frame.type == "turn.failed":
                break
        else:
            pytest.fail("turn did not fail")

    (turn,) = (await client.get(SESSION + "/snapshot", headers=AUTH)).json()["turns"]
    assert turn["id"] == frame.turn and turn["status"] == "FAILED"
    assert turn["error"] == frame.data["error"]
    assert turn["error"] == {"code": "unavailable", "message": "Try again later"}
    retry = await client.post(SUBMIT, headers=AUTH, json=BODY)
    assert retry.status_code == 200 and retry.json()["turn"] == turn


@pytest.mark.parametrize("cursor_source", ["after", "Last-Event-ID"])
async def test_quiet_event_stream_opens_before_new_events(
    tmp_path: Path, cursor_source: str
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        runtime = Runtime(store, ChatAgent(FakeModel()))
        await runtime.submit("main", "main", "old", "before")
        cursor = (await runtime.snapshot("main")).cursor
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        headers = [(b"authorization", AUTH["Authorization"].encode())]
        query = f"after={cursor}".encode()
        if cursor_source == "Last-Event-ID":
            headers.append((b"last-event-id", str(cursor).encode()))
            query = b"after=0"
        scope = {
            "type": "http",
            "method": "GET",
            "path": SESSION + "/events",
            "query_string": query,
            "headers": headers,
        }
        # Read ASGI chunks directly because HTTPX buffers the whole response.
        requests: asyncio.Queue[Message] = asyncio.Queue()
        responses: asyncio.Queue[Message] = asyncio.Queue()
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            tasks.create_task(app(scope, requests.get, responses.put))
            assert (await responses.get())["status"] == 200
            assert (await responses.get())["body"] == b": open\n\n"

            await runtime.submit("main", "main", "new", "after")
            queued, message = await store.events_after("main", cursor)
            for event in (queued, message):
                chunk = (await responses.get())["body"].decode()
                prefix = f"id: {event.id}\nevent: event\ndata: "
                assert chunk.startswith(prefix) and chunk.endswith("\n\n")
                assert json.loads(chunk.removeprefix(prefix)) == asdict(event)
            await requests.put({"type": "http.disconnect"})


async def test_invalid_requests_and_cursor_precedence(
    client: httpx.AsyncClient,
) -> None:
    assert_error(
        await client.post(SUBMIT, headers=AUTH, content=b"{"), 400, "invalid_request"
    )
    assert_error(
        await client.post(SUBMIT, headers=AUTH, json={"input": "missing id"}),
        400,
        "invalid_request",
    )
    assert_error(await client.get("/api/missing", headers=AUTH), 404, "not_found")
    async with asyncio.timeout(2):
        assert_error(
            await client.get(SESSION + "/events?after=bad", headers=AUTH),
            400,
            "invalid_request",
        )
        with_bad_header = await client.get(
            SESSION + "/events?after=0", headers=AUTH | {"Last-Event-ID": "bad"}
        )
        assert_error(with_bad_header, 400, "invalid_request")


@pytest.mark.parametrize("exc", [KeyError("bug"), ValueError("bug")])
async def test_internal_command_errors_are_not_bad_requests(
    runtime: Runtime, exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(runtime, "submit", AsyncMock(side_effect=exc))
    app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as http:
        result = await http.post(SUBMIT, headers=AUTH, json=BODY)
        assert result.status_code == 500 and "bug" not in result.text
