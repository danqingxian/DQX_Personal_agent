import asyncio
from pathlib import Path
from unittest.mock import Mock

import httpx

from dqx.hands.tools import Tools
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import ToolExecutor
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Executor, Replay, ToolCall, ToolOutcome
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def test_large_result_only_commits_preview_and_can_be_read_in_pages(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    text = "中文\r\n" * 2100 + "last line"
    lookup = Mock(spec=Executor)
    lookup.replay.return_value = Replay.SAFE
    lookup.start.return_value = ToolOutcome(text)
    block = {"type": "tool_use", "name": "lookup", "id": "find", "input": {}}
    model = FakeModel(Reply([block], "tool_use", {}), "done")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(store, ChatAgent(model), ToolExecutor(lookup, root)) as runtime,
    ):
        await runtime.submit("s", "t", "request", "look up")
        events = await until_done(runtime)

    (result,) = [e.data for e in events if e.type == "tool.result"]
    preview = result["result"]["content"]
    name = f"outputs/{result['execution_id']}.txt"
    assert (root / name).read_bytes() == text.encode()
    assert preview.startswith("中文") and name in preview
    assert "last line" not in str(events)
    assert model.calls[1][-1]["content"][0]["content"] == preview

    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, root)
        assert tools.replay("read_file") is Replay.SAFE
        first = await tools.start(read_call(name))
        assert first.content.startswith(text[:4096])
        assert "offset=4096" in first.content and "last line" not in first.content
        last = await tools.start(read_call(name, offset=8192))
        assert last == ToolOutcome(text[8192:])


async def test_query_preserves_unknown_and_reuses_the_execution_path(
    tmp_path: Path,
) -> None:
    lookup = Mock(spec=Executor)
    call = ToolCall("job", "turn", "lookup", "check", {}, Replay.QUERY)
    executor = ToolExecutor(lookup, tmp_path, limit=4)
    lookup.query.side_effect = [None, ToolOutcome("1234"), ToolOutcome("12345", True)]
    assert await executor.query(call) is None
    assert await executor.query(call) == ToolOutcome("1234")
    assert not await asyncio.to_thread((tmp_path / "outputs").exists)
    lookup.start.return_value = ToolOutcome("12345", True)
    first = await executor.start(call)
    assert first.is_error and "outputs/job.txt" in first.content
    assert await executor.query(call) == first
    assert (tmp_path / "outputs/job.txt").read_text() == "12345"


def read_call(path: str, **kwargs: object) -> ToolCall:
    return ToolCall(
        "read", "turn", "call", "read_file", {"path": path, **kwargs}, Replay.SAFE
    )


async def test_read_rejects_escapes_and_invalid_offsets(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "private"
    outside.write_text("untouched")
    (root / "parent").symlink_to(tmp_path, target_is_directory=True)
    (root / "link").symlink_to(outside)
    (root / "valid").write_text("safe")
    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, root)
        for path in ("../private", str(outside), "parent/private", "link", "."):
            assert (await tools.start(read_call(path))).is_error
        for invalid in (-1, True, "1", 1.5):
            assert (await tools.start(read_call("valid", offset=invalid))).is_error
        linked = Tools(http, root / "parent")
        assert (await linked.start(read_call("private"))).is_error


async def test_reread_after_later_observations_displace_a_saved_result(
    tmp_path: Path,
) -> None:
    import re

    from dqx.harness.fold import fold
    from tests.test_fold import message, result, use

    lookup = Mock(spec=Executor)
    lookup.replay.return_value = Replay.SAFE
    original = "中文" * 4200 + "last line"
    lookup.start.return_value = ToolOutcome(original)
    outcome = await ToolExecutor(lookup, tmp_path).start(
        ToolCall("job", "turn", "search", "lookup", {}, Replay.SAFE)
    )
    assert isinstance(outcome, ToolOutcome)
    history = [
        message(1, "assistant", use("search")),
        message(2, "user", result("search", outcome.content)),
    ]
    for i in range(8):
        history.extend(
            [
                message(3 + 2 * i, "assistant", use(str(i))),
                message(4 + 2 * i, "user", result(str(i), "x" * 4096)),
            ]
        )
    short = fold(history, "a")[1]["content"][0]["content"]
    match = re.search(r"read_file (outputs/[^ ]+) offset=0", short)
    assert match and "中文" not in short
    async with httpx.AsyncClient(trust_env=False) as http:
        tools = Tools(http, tmp_path)
        assert await tools.start(read_call(match[1], offset=8192)) == ToolOutcome(
            original[8192:]
        )
