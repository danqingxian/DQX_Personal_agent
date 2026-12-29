import asyncio
import hashlib
from collections.abc import AsyncIterator, Mapping
from pathlib import Path

import httpx
import pytest

from dqx.app.http import create_app
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from tests.fake import FakeModel
from tests.test_http import AUTH, assert_error
from tests.test_interactions import Mail, wait_for_approval
from tests.test_runtime import Clock, until_done
from tests.test_steer import wait_again

SUBMIT = "/api/sessions/s/threads/t/turns"
SNAPSHOT = "/api/sessions/s/snapshot"


async def check_retry(
    client: httpx.AsyncClient,
    url: str,
    turn: str,
    kind: str,
    body: Mapping[str, object],
) -> None:
    for _ in range(2):
        response = await client.post(url, json=body)
        assert response.status_code == 200
        assert response.json() == {
            "session": "s",
            "turn": turn,
            "kind": kind,
            "request_id": body["request_id"],
        }


@pytest.fixture
async def controls(tmp_path: Path) -> AsyncIterator[tuple[Runtime, httpx.AsyncClient]]:
    use = {
        "type": "tool_use",
        "name": "send_email",
        "id": "m",
        "input": {"subject": "hello"},
    }
    model = FakeModel(Reply([use], "tool_use", {}), "updated", "done")
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), Mail(), Policy()) as runtime,
    ):
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            yield runtime, client


async def test_interaction_snapshot_and_converted_retry(
    controls: tuple[Runtime, httpx.AsyncClient],
) -> None:
    runtime, client = controls
    async with asyncio.timeout(5):
        submitted = await client.post(
            SUBMIT, json={"request_id": "start", "input": "send"}
        )
        turn = submitted.json()["turn"]["id"]
        card = await wait_for_approval(runtime)
        state = (await client.get(SNAPSHOT)).json()
        (interaction,) = state["interactions"]
        (tool,) = state["tool_runs"]
        assert interaction["id"] == state["turns"][0]["wait"]["interaction"] == card
        assert state["turns"][0]["error"] is None
        assert interaction["turn"] == tool["turn"] == turn
        assert interaction["execution_id"] == tool["execution_id"]
        assert interaction["prompt"] == {
            "name": "send_email",
            "arguments": {"subject": "hello"},
            "policy": "always",
        }
        assert tool["state"] == "AWAITING_APPROVAL" and tool["result"] is None
        other = (await client.get("/api/sessions/other/snapshot")).json()
        assert not other["interactions"] and not other["tool_runs"]

        question = {"request_id": "follow", "input": "ready?"}
        converted = await client.post(SUBMIT, json=question)
        assert converted.status_code == 200 and converted.json()["converted"] == "steer"
        assert converted.json()["turn"]["request_id"] == "start"
        await wait_again(runtime, state["cursor"], card)
        url = f"/api/interactions/{card}/respond"
        answer: dict[str, object] = {
            "request_id": "reply",
            "answer": {"decision": "approve"},
        }
        malformed = answer | {"answer": {"decision": []}}
        assert_error(await client.post(url, json=malformed), 400, "invalid_request")
        await check_retry(client, url, turn, "answer", answer)
        assert_error(
            await client.post(url, json=answer | {"answer": {"decision": "deny"}}),
            409,
            "request_id_conflict",
        )
        assert_error(
            await client.post(url, json=answer | {"request_id": "second"}),
            409,
            "interaction_already_answered",
        )
        assert (await until_done(runtime))[-1].type == "turn.succeeded"
        retry = (await client.post(SUBMIT, json=question)).json()
        assert retry["converted"] == "steer" and retry["turn"]["id"] == turn
        assert retry["turn"]["status"] == "SUCCEEDED" and retry["turn"]["error"] is None
        final = (await client.get(SNAPSHOT)).json()
        assert final["turns"] == final["interactions"] == final["tool_runs"] == []


async def test_steer_and_cancel(controls: tuple[Runtime, httpx.AsyncClient]) -> None:
    runtime, client = controls
    async with asyncio.timeout(5):
        turn, _ = await runtime.submit("s", "t", "start", "send")
        card = await wait_for_approval(runtime)
        cursor = (await runtime.snapshot("s")).cursor
        url = f"/api/turns/{turn.id}"
        steer = {"request_id": "edit", "text": "shorter"}
        await check_retry(client, url + "/steer", turn.id, "steer", steer)
        await wait_again(runtime, cursor, card)
        await check_retry(
            client, url + "/cancel", turn.id, "cancel", {"request_id": "stop"}
        )
        assert_error(
            await client.post(url + "/cancel", json={"request_id": "late"}),
            409,
            "turn_closed",
        )
        final = (await client.get(SNAPSHOT)).json()
        assert final["turns"] == final["interactions"] == final["tool_runs"] == []


async def test_invalid_controls(controls: tuple[Runtime, httpx.AsyncClient]) -> None:
    _, client = controls
    for path, fields in (
        ("/api/turns/missing/steer", {"text": "shorter"}),
        ("/api/turns/missing/cancel", {}),
        ("/api/interactions/missing/respond", {"answer": {"decision": "approve"}}),
    ):
        assert_error(await client.post(path, json=fields), 400, "invalid_request")
        assert_error(
            await client.post(path, json={"request_id": "r", **fields}),
            404,
            "not_found",
        )
