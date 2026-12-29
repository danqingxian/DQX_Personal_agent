import asyncio
import json
from pathlib import Path
from typing import Any

from scripts.dev import _stack, record
from scripts.dev_model import Text, Tool, decide
from scripts.dev_record import Data


def test_steps_follow_paired_results_since_the_last_owner_text() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": "审批"}]}
    ]
    for name in ("mail_search", "mail_read", "mail_send"):
        step = decide(messages)
        assert isinstance(step, Tool) and step.name == name
        call = f"tool-{len(messages)}"
        messages.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": call, "name": name}],
            }
        )
        assert decide(messages) == step
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": call, "content": "OK"}
                ],
            }
        )

    sent = decide(messages)
    assert isinstance(sent, Text) and "sent" in sent.value.lower()
    messages[-1]["content"][0].update(is_error=True, content="Approval denied")
    denied = decide(messages)
    assert isinstance(denied, Text) and "denied" in denied.value.lower()

    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Local time"},
                {"type": "text", "text": "审批"},
            ],
        }
    )
    first = decide(messages)
    assert isinstance(first, Tool) and first.name == "mail_search"


def _assert_waiting_checkpoints(fixture: Data, events: list[Data]) -> None:
    turn_id = fixture["commands"][0]["response"]["turn"]["id"]
    waits = [e for e in events if e["turn"] == turn_id and e["type"] == "turn.waiting"]
    assert fixture["checkpoints"]
    for checkpoint, event in zip(fixture["checkpoints"], waits, strict=True):
        assert checkpoint["cursor"] >= event["id"]
        (turn,) = checkpoint["turns"]
        (card,) = checkpoint["interactions"]
        assert turn["id"] == card["turn"] == turn_id
        assert turn["status"] == "WAITING"
        assert turn["wait"] is not None
        assert turn["wait"] == event["data"]
        assert card["id"] == turn["wait"]["interaction"]


async def test_record_approval() -> None:
    fixture = await record("approval")
    events = [f["data"] for f in fixture["frames"] if f["kind"] == "event"]
    _assert_waiting_checkpoints(fixture, events)
    assert events[-1]["type"] == "turn.succeeded"
    assert fixture["snapshot_end"]["interactions"] == []
    assert any(f["kind"] == "delta" for f in fixture["frames"])
    calls = [e["data"] for e in events if e["type"] == "model.called"]
    assert len(calls) == 4
    assert all(c["cost_usd"] > 0 and c["cache_read_input_tokens"] > 0 for c in calls)
    card = next(
        e["data"]
        for e in events
        if e["type"] == "interaction.requested"
        and e["data"]["prompt"]["name"] == "mail_send"
    )
    assert any(
        e["type"] == "interaction.resolved"
        and e["data"]["id"] == card["id"]
        and e["data"]["answer"]["decision"] == "approve"
        for e in events
    )
    assert any(
        e["type"] == "tool.result"
        and e["data"]["execution_id"] == card["execution_id"]
        and e["data"]["state"] == "SUCCEEDED"
        for e in events
    )


async def test_record_restart() -> None:
    fixture = await record("restart")
    turn = fixture["commands"][0]["response"]["turn"]["id"]
    events = [f["data"] for f in fixture["frames"] if f["kind"] == "event"]
    assert [
        (e["turn"], e["data"]["run"]) for e in events if e["type"] == "turn.started"
    ] == [(turn, 1), (turn, 2)]
    assert events[-1]["type"] == "turn.succeeded"
    assert [e["id"] for e in events] == sorted({e["id"] for e in events})
    end = fixture["snapshot_end"]
    assert end["cursor"] == events[-1]["id"]
    (reply,) = [m for m in end["messages"] if m["role"] == "assistant"]
    assert reply["turn"] == turn and reply["content"][0]["text"]


async def test_record_unknown_reconciles_the_same_send_without_retry() -> None:
    fixture = await record("unknown")
    events = [f["data"] for f in fixture["frames"] if f["kind"] == "event"]
    _assert_waiting_checkpoints(fixture, events)
    (send,) = [
        e["data"]["execution_id"]
        for e in events
        if e["type"] == "tool.requested" and e["data"]["name"] == "mail_send"
    ]
    assert [
        e["type"]
        for e in events
        if e["data"].get("execution_id") == send
        and e["type"] in {"tool.started", "tool.unknown", "tool.result"}
    ] == ["tool.started", "tool.unknown", "tool.result"]
    (card,) = [
        e["data"]
        for e in events
        if e["type"] == "interaction.requested" and e["data"]["kind"] == "reconcile"
    ]
    assert card["execution_id"] == send
    (checkpoint,) = [
        c for c in fixture["checkpoints"] if c["interactions"][0]["kind"] == "reconcile"
    ]
    assert checkpoint["interactions"][0]["id"] == card["id"]
    assert any(
        run["execution_id"] == send and run["state"] == "UNKNOWN"
        for run in checkpoint["tool_runs"]
    )
    answer = fixture["commands"][-1]
    assert answer["path"] == f"/api/interactions/{card['id']}/respond"
    assert answer["body"]["answer"]["decision"] == "happened"
    assert events[-1]["type"] == "turn.succeeded"


async def test_one_dev_runtime_serves_chat_and_watched_pages(tmp_path: Path) -> None:
    async with asyncio.timeout(40), _stack(tmp_path, 0) as (client, _):
        uploaded = (
            (
                await client.post(
                    "/api/files",
                    json={"request_id": "file", "name": "quote.txt", "content": "MTAw"},
                )
            )
            .raise_for_status()
            .json()
        )
        ref = uploaded["ref"]
        chat, page = await asyncio.gather(
            client.post(
                "/api/sessions/main/threads/main/turns",
                json={"request_id": "chat", "input": "hello"},
            ),
            client.post(
                "/api/pages",
                json={
                    "request_id": "page",
                    "goal": "对照报价",
                    "watch": True,
                    "sources": [{"type": "file", "ref": ref}],
                },
            ),
        )
        chat.raise_for_status()
        page.raise_for_status()

        async def ready(edition: int) -> dict[str, Any]:
            while True:
                (current,) = (
                    (await client.get("/api/pages")).raise_for_status().json()["pages"]
                )
                assert current["status"] != "error", current["error"]
                if current["edition"] == edition:
                    return current
                await asyncio.sleep(0.1)

        first = await ready(1)
        assert first["sections"][0]["rows"][0]["text"] == "100"
        (
            await client.put(
                "/api/files/" + ref, json={"request_id": "new", "content": "MjAw"}
            )
        ).raise_for_status()
        updated = await ready(2)
        assert (
            updated["automatic"] == 1
            and updated["sections"][0]["rows"][0]["text"] == "200"
        )
        snapshot = (await client.get("/api/sessions/main/snapshot")).json()
        assert snapshot["messages"][-1]["content"][0]["text"] == "Received: hello"
        assert (await client.get("/api/usage")).json()["calls"] == 3
        async with client.stream(
            "GET", "/api/sessions/pages/events?after=0"
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    if event.get("type") == "notify.delivered":
                        assert event["data"]["item"] == first["id"]
                        break
