import asyncio
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.harness.skills import Skills
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ToolCall
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def test_skill_body_is_loaded_on_demand_from_index_only(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    path = root / "brief" / "SKILL.md"
    path.parent.mkdir(parents=True)
    header = "---\nname: brief\ndescription: Daily review\n---\n"
    path.write_text(header + "old content")
    skills = Skills(root)
    await asyncio.to_thread(skills.load_index)
    use = {
        "type": "tool_use",
        "id": "lookup",
        "name": "load_skill",
        "input": {"name": "brief"},
    }
    model = FakeModel(Reply([use], "tool_use", {}), "done")
    path.write_text(header + "updated body")
    async with (
        asyncio.timeout(5),
        SQLiteStore(tmp_path, Clock()) as store,
        Runtime(
            store,
            ChatAgent(model, skills.definitions, skills=skills.index),
            skills,
            Policy(),
        ) as runtime,
    ):
        await runtime.submit("s", "t", "1", "Help")
        await until_done(runtime)
    first, second = model.calls
    assert "Daily review" in str(first)
    assert first[0] == second[0] and "body" not in str(first)
    assert second[-1]["content"][0]["content"] == "updated body"
    unsafe = ToolCall(
        "id", "turn", "call", "load_skill", {"name": "../brief"}, Replay.SAFE
    )
    assert (await skills.start(unsafe)).is_error


def test_inconsistent_index_rejected(tmp_path: Path) -> None:
    folder = tmp_path / "example"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: another\ndescription: words\n---\nText"
    )
    with pytest.raises(ValueError):
        Skills(tmp_path).load_index()
