import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

from dqx.app import groups
from dqx.app.bots import Bots
from dqx.app.channels.feishu import Feishu
from dqx.app.commands import setup
from dqx.app.timers import Timers
from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.runtime.crash import KILLED
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from evals.clock import Clock
from tests.fake import FakeModel
from tests.test_items import claim


async def delivery(path: Path) -> None:
    def api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "uuid" not in body:
            return httpx.Response(200, json={"tenant_access_token": "offline"})
        # A separate recipient deduplicates outbox IDs across process deaths.
        record = path / (body["uuid"] + ".receipt")
        if not record.exists():
            record.write_text(body["content"])
        return httpx.Response(200, json={"code": 0})

    async with (
        SQLiteStore(path, Clock(2)) as store,
        httpx.AsyncClient(transport=httpx.MockTransport(api)) as http,
    ):
        feishu = Feishu(store, http, "s", "room", "owner", "app", "offline")
        await feishu.drain()


async def test_verified_inbound_retry_and_send_crash(tmp_path: Path) -> None:
    async with SQLiteStore(tmp_path, Clock(1)) as store, httpx.AsyncClient() as http:
        await setup(store)
        await Bots(store, "iris").setup("script", ["schedule"])
        await groups.configure(store, "s", "group", True, ["iris"], "iris")
        runtime = Runtime(store, ChatAgent(FakeModel()), Timers(), Policy())
        channel = Feishu(store, http, "s", "room", "owner", "app", "offline")
        msg = {
            "message_id": "event",
            "message_type": "text",
            "chat_type": "group",
            "chat_id": "room",
            "content": json.dumps({"text": "hello"}),
        }
        sender = {"sender_type": "user", "sender_id": {"open_id": "other"}}
        event = {
            "header": {"app_id": "app", "event_type": "im.message.receive_v1"},
            "event": {"message": msg, "sender": sender},
        }
        with pytest.raises(PermissionError):
            await channel.receive(runtime, event)
        sender["sender_id"] = {"open_id": "owner"}
        first = await channel.receive(runtime, event)
        assert first == await channel.receive(runtime, event)
        (turn,) = (await store.snapshot("s")).turns
        run = await claim(runtime, turn.id)
        await run.reply(
            [
                {
                    "type": "tool_use",
                    "id": "a",
                    "name": "schedule",
                    "input": {"cron": "0 7 * * *", "note": "check"},
                }
            ]
        )
        await run.settle()
        (card,) = (await store.snapshot("s")).interactions
        await delivery(tmp_path)
        value = {"interaction": card["id"], "decision": "deny"}
        button = {
            "header": {
                "app_id": "app",
                "event_type": "card.action.trigger",
                "event_id": "button",
            },
            "event": {
                "operator": {"open_id": "owner"},
                "context": {"open_chat_id": "room"},
                "action": {"value": value},
            },
        }
        assert await channel.receive(runtime, button) == await channel.receive(
            runtime, button
        )
        run = await claim(runtime, turn.id)
        await run.settle()
        await run.reply([{"type": "text", "text": "finished"}])
    victim = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;from tests.test_feishu import delivery;asyncio.run(delivery(Path(sys.argv[1])))",
        str(tmp_path),
        env=os.environ | {"DQX_CRASH_AT": "feishu.sent"},
    )
    assert await victim.wait() == KILLED
    await delivery(tmp_path)
    await delivery(tmp_path)
    receipts = await asyncio.to_thread(
        lambda: [r.read_text() for r in tmp_path.glob("*.receipt")]
    )
    assert len(receipts) == 2
    assert sum("finished" in r for r in receipts) == 1
    assert sum(card["id"] in r for r in receipts) == 1
