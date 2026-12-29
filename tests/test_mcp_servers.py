import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters


def client(name: str, directory: Path) -> Client:
    return Client(
        StdioServerParameters(
            command=sys.executable,
            args=["-m", f"mcp_servers.{name}", str(directory)],
        ),
        read_timeout_seconds=5,
    )


async def call(server: Client, name: str, **arguments: object) -> dict[str, Any]:
    result = await server.call_tool(name, arguments)
    assert not result.is_error and result.structured_content is not None, result.content
    return result.structured_content


async def test_mail_search_read_and_independent_sinks(tmp_path: Path) -> None:
    path = tmp_path / "mail.json"
    recent = {
        "from": "Mentor",
        "subject": "讨论",
        "body": "明天喝茶",
        "date": "2026-12-12T10:00+08:00",
    }
    old = {**recent, "date": "2026-11-01T00:00Z"}
    data = {"clock": "2026-12-12T05:00Z", "inbox": [old, recent]}
    await asyncio.to_thread(path.write_text, json.dumps(data))
    async with client("mail", tmp_path) as first, client("mail", tmp_path) as second:
        found = await call(first, "mail_search", query="mentor 茶", days=2)
        (message,) = found["messages"]
        assert "body" not in message
        preview = await call(first, "mail_read", id=message["id"], max_chars=2)
        assert preview["body"] == "明天" and preview["truncated"] is True
        assert await call(first, "mail_read", id=message["id"]) == {
            "id": message["id"],
            **recent,
        }
        assert (await first.call_tool("mail_read", {"id": "missing"})).is_error
        draft, sent = await asyncio.gather(
            call(first, "mail_save_draft", to="mentor", subject="讨论", body="待定"),
            call(second, "mail_send", to="friend", subject="晚饭", body="好的"),
        )
    saved = json.loads(await asyncio.to_thread(path.read_text))
    assert saved["drafts"] == [draft]
    assert saved["outbox"] == [sent]
    assert sent["body"] == "好的"


async def test_mail_changes_reject_rewritten_history_and_defer_later_arrivals(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mail.json"
    inbox = [{"id": "old", "from": "mentor@localhost"}]

    async def save() -> None:
        await asyncio.to_thread(path.write_text, json.dumps({"inbox": inbox}))

    await save()
    async with client("mail", tmp_path) as server:
        baseline = await call(server, "mail_changes")
        assert baseline["ids"] == []
        ids = [f"mail-{i}" for i in range(9)]
        inbox.extend({"id": key} for key in ids)
        await save()
        page = await call(server, "mail_changes", after=baseline["next"])
        assert page["ids"] == ids[:8]
        resume = {"after": page["next"], "through": page["upper"]}
        inbox.append({"id": "later"})
        await save()
        tail = await call(server, "mail_changes", **resume)
        assert tail["ids"] == ids[8:] and tail["next"] == page["upper"]
        assert (await call(server, "mail_changes", after=tail["next"]))["ids"] == [
            "later"
        ]

        # Same count and ids, but the as-yet unread message changed.
        inbox[-2]["body"] = "新的面试时间"
        await save()
        assert (await server.call_tool("mail_changes", resume)).is_error
        del inbox[0]
        await save()
        assert (
            await server.call_tool("mail_changes", {"after": page["next"]})
        ).is_error


async def test_calendar_persistence_overlap_and_edit_rollback(tmp_path: Path) -> None:
    async with client("calendar", tmp_path) as server:
        meeting = await call(
            server,
            "calendar_create",
            title="Tea",
            start="2026-12-12T16:00+08:00",
            end="2026-12-12T17:00+08:00",
            timezone="Asia/Singapore",
            attendees=["mentor"],
        )
    async with client("calendar", tmp_path) as server:
        result = await call(
            server,
            "calendar_list",
            time_min="2026-12-12T08:30Z",
            time_max="2026-12-12T10:00Z",
        )
        assert result["events"] == [meeting]
        after = await call(server, "calendar_list", time_min="2026-12-12T09:00Z")
        assert after["events"] == []
        key = meeting["id"]
        invalid = await server.call_tool(
            "calendar_update", {"id": key, "end": "2026-12-12T07:00Z"}
        )
        assert invalid.is_error
        updated = await call(server, "calendar_update", id=key, title="Lunch")
        assert updated == {**meeting, "title": "Lunch"}
        assert await call(server, "calendar_delete", id=key) == updated
        assert (await call(server, "calendar_list"))["events"] == []
