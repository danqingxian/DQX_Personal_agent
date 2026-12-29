"""Page tests use the real Team, gate, metering and directory with a scripted model."""

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from uuid import uuid4

from dqx.app import bots, delegation
from dqx.app.commands import setup
from dqx.app.main import Team
from dqx.app.pages import agent, files
from dqx.app.pages.compose import Data
from dqx.app.pages.library import Library
from dqx.app.pages.materials import Materials
from dqx.app.pages.writer import Writer
from dqx.harness.agent import ChatAgent, ModelCalls
from dqx.harness.executor import Registry
from dqx.harness.memory import Memory
from dqx.harness.policy import Policy
from dqx.harness.usage import Rates, Usage
from dqx.model.client import Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Message
from tests.test_bots import profile


async def initialize(store: SQLiteStore) -> bots.Bots:
    await setup(store)
    await Memory(store).setup()
    directory = bots.Bots(store, "dqx")
    await directory.setup("script", ["send_email", "remember", "browser_open"])
    await delegation.setup(store)
    await agent.setup(directory)
    return directory


async def member(directory: bots.Bots, key: str, name: str, role: str) -> str:
    bot = profile(key, ["send_email", "remember"]) | {
        "persona": bots.persona(name, role, role),
        "model": "model-" + key,
    }
    await directory.change("POST", key, key, bot)
    return key


def library(
    directory: bots.Bots, respond: Callable[[str], str], usage: Usage | None = None
) -> Library:
    store = directory.store
    meter = usage or Usage(store)
    slots = asyncio.Semaphore(2)

    class Script:
        def __init__(self, name: str) -> None:
            self.model = name

        async def stream(
            self, system: str, messages: list[Message], tools: list[Data] | None = None
        ) -> AsyncIterator[Reply]:
            answer = respond(messages[-1]["content"][-1]["text"])
            yield Reply(
                [{"type": "text", "text": answer}],
                "end_turn",
                {"input_tokens": 24, "output_tokens": 11},
            )

    materials = Materials(store)

    def desk(name: str) -> agent.Desk:
        return agent.Desk(
            materials, Writer(ModelCalls(Script(name), Rates()), meter, slots)
        )

    def chat(queued: Data) -> tuple[ChatAgent, Registry]:
        return ChatAgent(Script(queued["bot"]["model"]), usage=meter), Registry()

    team = Team(store, chat, desk)
    return Library(store, Runtime(store, team, team, Policy()), directory.main)


async def upload(store: SQLiteStore, name: str, data: bytes | str) -> Data:
    content = data.encode() if isinstance(data, str) else data
    saved = await files.change(
        store,
        "POST",
        None,
        {
            "name": name,
            "request_id": uuid4().hex,
            "content": base64.b64encode(content).decode(),
        },
    )
    return {"type": "file", "ref": saved["ref"]}


async def replace(store: SQLiteStore, source: Data, data: bytes | str) -> None:
    content = data.encode() if isinstance(data, str) else data
    await files.change(
        store,
        "PUT",
        source["ref"],
        {"request_id": uuid4().hex, "content": base64.b64encode(content).decode()},
    )
