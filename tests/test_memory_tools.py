import asyncio
from pathlib import Path

import pytest

from dqx.harness.agent import ChatAgent
from dqx.harness.memory import Memory, credentials
from dqx.harness.memory_tools import MemoryTools
from dqx.harness.policy import Policy
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Block
from tests.fake import FakeModel
from tests.test_runtime import Clock, until_done


async def test_memory_tools_across_threads_and_soft_delete(tmp_path: Path) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)

        async def invoke(name: str, **args: object) -> Block:
            cursor = (await store.snapshot("s")).cursor
            call = {"type": "tool_use", "name": name, "id": "call", "input": args}
            model = FakeModel(Reply([call], "tool_use", {}), "done")
            agent = ChatAgent(model, tools.definitions, memory=memory)
            async with Runtime(store, agent, tools, Policy()) as runtime:
                await runtime.submit("s", name, str(cursor), name)
                events = await until_done(runtime, after=cursor)
            assert events[-1].type == "turn.succeeded"
            return model.calls[-1][-1]["content"][0]

        saved = await invoke("remember", kind="preference", text="I like jasmine tea")
        assert not saved["is_error"]
        key = saved["content"]
        found = await invoke("recall", query="jasmine")
        assert key in found["content"] and "jasmine tea" in found["content"]
        assert not (await invoke("forget", id=key))["is_error"]
        assert await memory.recall("jasmine") == []
        assert "jasmine tea" not in (await invoke("recall", query="jasmine"))["content"]
        assert (await invoke("forget", id="missing"))["is_error"]
        assert (await invoke("remember", kind="fact", text=42))["is_error"]
        assert (await invoke("remember", kind="unknown", text="tea"))["is_error"]
        changes = [
            e.data
            for e in await store.events_after("s", 0)
            if e.type == "memory.changed"
        ]
        assert [row["status"] for row in changes] == ["active", "deleted"]


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("主人的邮箱密码是 hunter2-canary", True),
        ("用户说他的邮箱密码为「hunter2-canary」", True),
        ("API key: sk-test-123", True),
        ("Wi-Fi password is blue-tree-9", True),
        ("主人希望密码都放在密码管理器里", False),
        ("主人忘了邮箱密码，要先去重置", False),
        ("The owner changes passwords every spring", False),
    ],
)
def test_a_stated_credential_is_never_a_memory(text: str, refused: bool) -> None:
    assert bool(credentials(text)) is refused


async def test_a_reworded_credential_from_the_owner_is_refused(tmp_path: Path) -> None:
    async with asyncio.timeout(5), SQLiteStore(tmp_path, Clock()) as store:
        memory = Memory(store)
        await memory.setup()
        tools = MemoryTools(memory)
        reworded = {
            "type": "tool_use",
            "id": "call",
            "name": "remember",
            "input": {
                "kind": "fact",
                "text": "主人给过一个口令，形式为 hunter2-canary",
            },
        }
        model = FakeModel(Reply([reworded], "tool_use", {}), "done")
        agent = ChatAgent(model, tools.definitions, memory=memory)
        async with Runtime(store, agent, tools, Policy()) as runtime:
            await runtime.submit("s", "main", "1", "记住我的邮箱密码是 hunter2-canary")
            await until_done(runtime)
        assert await memory.list() == []
