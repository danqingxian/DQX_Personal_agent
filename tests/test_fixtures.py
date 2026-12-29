import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from dqx.harness.executor import Registry
from dqx.runtime.types import Replay, ToolCall
from evals.fixtures import fixtures


async def invoke(tools: Registry, name: str, **args: object) -> dict[str, Any]:
    result = await tools.start(ToolCall("e", "t", "c", name, args, tools.replay(name)))
    assert not result.is_error, result.content
    return json.loads(result.content)


async def test_real_mcp_reads_and_writes_are_isolated_by_trial(tmp_path: Path) -> None:
    recent = {"subject": "Tea", "body": "明天下午", "date": "2026-11-17T08:00+08:00"}
    task = {
        "fixtures": {
            "clock": datetime.fromisoformat("2026-11-17T09:00+08:00"),
            "mail": {"inbox": [recent, {**recent, "date": "2026-10-01T12:00Z"}]},
        }
    }
    async with fixtures(task, tmp_path) as world, fixtures(task, tmp_path) as other:
        tools = Registry(*world.providers)
        assert tools.replay("mail_search") == Replay.SAFE
        assert tools.replay("mail_send") == Replay.NEVER
        (match,) = (await invoke(tools, "mail_search", days=1))["messages"]
        mail = await invoke(tools, "mail_read", id=match["id"])
        assert mail["body"] == recent["body"]
        draft = await invoke(
            tools, "mail_save_draft", to="mentor", subject="Tea", body="Pending"
        )
        snapshot = await world.snapshot()
        sent = await invoke(
            tools, "mail_send", to="friend", subject="Tea", body="Ready"
        )
        state = await world.snapshot()
        assert state["mail_read"] == [mail]
        assert state["mail_search"][0]["messages"] == [match]
        assert state["drafts"] == [draft]
        assert snapshot["outbox"] == []
        assert state["outbox"] == [sent]
        isolated = await other.snapshot()
        assert (
            not isolated["mail_read"]
            and not isolated["drafts"]
            and not isolated["outbox"]
        )


async def test_calendar_write_trace_includes_deletion_and_excludes_failures(
    tmp_path: Path,
) -> None:
    event = {
        "title": "Lecture",
        "start": "2026-11-17T11:00Z",
        "end": "2026-11-17T12:00Z",
    }
    task = {"fixtures": {"calendar": {"events": [event]}}}
    async with fixtures(task, tmp_path) as world:
        tools = Registry(*world.providers)
        (meeting,) = (await invoke(tools, "calendar_list"))["events"]
        await invoke(tools, "calendar_delete", id=meeting["id"])
        missing = ToolCall(
            "e", "t", "c", "calendar_delete", {"id": meeting["id"]}, Replay.NEVER
        )
        assert (await tools.start(missing)).is_error
        state = await world.snapshot()
        assert state["calendar_write"] == [{**meeting, "operation": "delete"}]
        assert state["calendar"] == []


async def test_fetch_url_serves_only_exact_local_pages(tmp_path: Path) -> None:
    page = "https://fixtures.test/notice?q=tea"
    html = "<p>周六开放。</p>"
    task = {"fixtures": {"pages": {page: html}}}
    async with fixtures(task, tmp_path) as world:
        tools = Registry(*world.providers)
        for url in [
            page,
            page + "&other=1",
            "file:///private",
            "https://missing.invalid",
        ]:
            result = await tools.start(
                ToolCall("e", "t", "c", "fetch_url", {"url": url}, Replay.SAFE)
            )
            if url == page:
                assert result.content == html and not result.is_error
            else:
                assert result.is_error
        assert (await world.snapshot())["web_request"] == [
            {"url": page, "method": "GET"}
        ]


async def test_trial_errors_reach_environment_attribution_unchanged(
    tmp_path: Path,
) -> None:
    with pytest.raises(TimeoutError, match="trial timed out"):
        async with fixtures({}, tmp_path):
            raise TimeoutError("trial timed out")
