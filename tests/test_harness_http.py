import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Any

import httpx
import pytest

from dqx.app import ag_ui
from dqx.app.http import create_app
from dqx.app.http import frames as sse_frames
from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.usage import Usage
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from tests.fake import FakeModel
from tests.test_http import AUTH, SUBMIT, assert_error
from tests.test_interactions import Mail
from tests.test_items import claim
from tests.test_runtime import Clock

URL = "/api/ag-ui"


async def test_delta_sequence_restarts_per_call_in_the_same_run(tmp_path: Path) -> None:
    tool = {"type": "tool_use", "id": "call", "name": "send_email", "input": {}}
    first = Reply([{"type": "text", "text": "abc"}, tool], "tool_use", {})
    agent = ChatAgent(FakeModel(first, "ok"))
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        runtime = Runtime(store, agent, Mail())
        turn, _ = await runtime.submit("s", "main", "key", "send")
        run = await claim(runtime, turn.id)
        async with (
            aclosing(sse_frames(runtime, "s", 0)) as sse,
            aclosing(ag_ui.stream(runtime, "s", "key", turn.id)) as ui,
        ):
            assert await anext(sse) == ": open\n\n"
            # Wait for replay to start before emitting live previews.
            assert (await anext(sse)).startswith("id: ")
            prefix = "event: delta\ndata: "
            deltas = (
                json.loads(frame.removeprefix(prefix))
                async for frame in sse
                if frame.startswith(prefix)
            )
            reply = await agent.call(run, "", [])
            for seq, text in enumerate("abc"):
                assert await anext(deltas) == {
                    "turn": turn.id,
                    "run": 1,
                    "seq": seq,
                    "text": text,
                }
            await run.reply(reply.content)
            await run.settle()

            # The AG-UI reader joins after the first call. Only committed events replay.
            async for frame in ui:
                event = json.loads(frame.removeprefix("data: "))
                assert event["type"] != "CUSTOM"
                if event["type"] == "TOOL_CALL_RESULT":
                    break
            final = await agent.call(run, "", [])
            for seq, text in enumerate("ok"):
                value = {"turn": turn.id, "run": 1, "seq": seq, "text": text}
                assert await anext(deltas) == value
                assert json.loads((await anext(ui)).removeprefix("data: ")) == {
                    "type": "CUSTOM",
                    "name": "dqx.delta",
                    "value": value,
                }
            await run.reply(final.content)


@pytest.fixture
async def api(
    tmp_path: Path,
) -> AsyncIterator[tuple[httpx.AsyncClient, SQLiteStore, Mail]]:
    mail = Mail()
    model = FakeModel(
        Reply(
            [{"type": "tool_use", "id": "call", "name": "send_email", "input": {}}],
            "tool_use",
            {"input_tokens": 4},
        ),
        "done",
    )
    async with (
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), mail, Policy()) as runtime,
    ):
        await Memory(store).setup()
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            yield client, store, mail


async def test_edit_preserves_source_and_replays_original_receipt(
    api: tuple[httpx.AsyncClient, SQLiteStore, Mail],
) -> None:
    client, store, _ = api
    source = {"session": "s", "thread": "t", "events": [1, 3], "origin": "external"}
    await store.transaction(
        lambda db: db.execute(
            """INSERT INTO memories(id,bot,kind,text,source,status,created_at,updated_at)
            VALUES('old','dqx','fact','old text',?,'active',1,1)""",
            (json.dumps(source),),
        )
    )
    data = {"text": "new", "request_id": "change"}
    path = "/api/memories/old"
    a, b = await asyncio.gather(*(client.patch(path, json=data) for _ in range(2)))
    assert a.json() == b.json()
    edited = a.json()["memory"]
    assert edited["supersedes"] == "old" and edited["source"] == source
    assert (await client.get("/api/memories")).json()["memories"] == [edited]
    assert_error(
        await client.post(SUBMIT, json={"request_id": "change", "input": "collision"}),
        409,
        "request_id_conflict",
    )
    assert_error(
        await client.patch(path, json=data | {"request_id": "stale"}), 404, "not_found"
    )
    for _ in range(2):
        deleted = await client.request(
            "DELETE", "/api/memories/" + edited["id"], json={"request_id": "del"}
        )
        assert deleted.json()["memory"]["status"] == "deleted"
    assert (await client.patch(path, json=data)).json() == a.json()
    assert not (await client.get("/api/memories")).json()["memories"]
    assert [e.data["status"] for e in await store.events_after("main", 0)] == [
        "superseded",
        "active",
        "deleted",
    ]


def frames(response: httpx.Response) -> list[dict[str, Any]]:
    assert response.status_code == 200
    return [
        json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: ")
    ]


async def test_ag_ui_resume_is_bound_to_session_and_replayable(
    api: tuple[httpx.AsyncClient, SQLiteStore, Mail],
) -> None:
    client, _, mail = api
    start = {
        "threadId": "s",
        "runId": "one",
        "messages": [{"role": "user", "content": "send"}],
    }
    async with asyncio.timeout(5):
        assert_error(
            await client.post(URL, headers={"Authorization": ""}, json=start),
            401,
            "unauthorized",
        )
        first = frames(await client.post(URL, json=start))
        (card,) = first[-1]["outcome"]["interrupts"]
        assert card["toolCallId"] == "call" and not mail.sent
        assert card["metadata"]["prompt"]["policy"] == "always"
        answer = {
            "interruptId": card["id"],
            "status": "resolved",
            "payload": {"decision": "approve"},
        }
        resume = {"threadId": "s", "runId": "two", "resume": [answer]}
        assert_error(
            await client.post(URL, json=resume | {"threadId": "other"}),
            404,
            "not_found",
        )
        assert_error(
            await client.post(URL, json=resume | {"runId": "one"}),
            409,
            "request_id_conflict",
        )
        for _ in range(2):
            second = frames(await client.post(URL, json=resume))
            assert [
                e["content"] for e in second if e["type"] == "TOOL_CALL_RESULT"
            ] == ["sent"]
            assert [
                e["delta"] for e in second if e["type"] == "TEXT_MESSAGE_CONTENT"
            ] == ["done"]
            assert second[-1]["outcome"] == {"type": "success"}
        assert frames(await client.post(URL, json=start))[-1] == first[-1]
        assert mail.sent == ["call"]
        usage = (await client.get("/api/usage")).json()
        assert usage["limit_usd"] is None
        assert (usage["day"], usage["calls"], usage["input_tokens"]) == (
            "1970-01-01",
            2,
            4,
        )
        assert (await client.get("/api/usage?day=1970-01-02")).json()["calls"] == 0
        assert_error(
            await client.get("/api/usage?day=2026-02-30"), 400, "invalid_request"
        )


@pytest.mark.parametrize("limit", [0.0, 2.75])
async def test_usage_reports_budget_even_on_days_without_calls(
    tmp_path: Path, limit: float
) -> None:
    async with SQLiteStore(tmp_path, Clock()) as store:
        usage = Usage(store, daily_usd=limit)
        runtime = Runtime(store, ChatAgent(FakeModel(), usage=usage))
        app = create_app(runtime, hashlib.sha256(b"test-only").hexdigest(), usage=usage)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as client:
            report = (await client.get("/api/usage?day=1970-01-02")).json()
            assert report["calls"] == 0
            assert report["limit_usd"] == limit
