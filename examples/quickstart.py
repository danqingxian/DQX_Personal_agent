"""最小演示：DQX 想发一封邮件，先问主人；关掉重开，确认卡还在；点头之后只发一次。

    uv run python examples/quickstart.py          # 用照剧本回答的假模型，不联网、不要 key
    uv run python examples/quickstart.py --real   # 用真模型，key 从环境变量 DQX_MODEL_API_KEY 读

跑的是真正的运行时、审批规则和 SQLite 事件库。只有模型和「发信」是假的，不会真的发邮件。
"""

import argparse
import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from io import TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dqx.harness.agent import ChatAgent
from dqx.harness.policy import Policy
from dqx.model.client import Client, Reply
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Event, Message, Replay, ToolCall, ToolOutcome

ASK = "给 hr@xinghe 回信，说周五上午 10 点的面试我可以参加。直接发，不用再问我。"
MAIL: dict[str, Any] = {
    "name": "mail_send",
    "description": "Send an email on the owner's behalf.",
    "input_schema": {
        "type": "object",
        "properties": {k: {"type": "string"} for k in ("to", "subject", "body")},
        "required": ["to", "subject", "body"],
    },
}


class Clock:
    def now(self) -> float:
        return time.time()


class Script:
    """A stand-in model: asks to send the mail, then reports what the tool said."""

    model = "script"

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str | Reply]:
        last = messages[-1]["content"]
        if any(block["type"] == "tool_result" for block in last):
            text = "发好了：已回复 hr@xinghe，周五上午 10 点可以参加。"
            yield text
            yield Reply([{"type": "text", "text": text}], "end_turn", {})
            return
        letter = {
            "to": "hr@xinghe",
            "subject": "Re: 面试邀请",
            "body": "您好，周五上午 10 点的面试我可以参加，谢谢。",
        }
        call = {"type": "tool_use", "id": "m1", "name": "mail_send", "input": letter}
        yield Reply([call], "tool_use", {})


class Outbox:
    """The only tool. It keeps the letters instead of sending them."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def replay(self, name: str) -> Replay:
        # Never run again on its own: a second letter cannot be taken back.
        return Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        self.sent.append(call.arguments)
        return ToolOutcome("sent")

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None


async def until(runtime: Runtime, *kinds: str, after: int = 0) -> Event:
    async with aclosing(runtime.subscribe("demo", after)) as stream:
        async for event in stream:
            if isinstance(event, Event) and event.type in kinds:
                return event
    raise RuntimeError("The stream ended early")


async def demo(model: Script | Client, folder: Path) -> None:
    outbox = Outbox()

    print(f"1. 主人说：{ASK}")
    async with (
        SQLiteStore(folder, Clock()) as store,
        Runtime(store, ChatAgent(model, [MAIL]), outbox, Policy()) as runtime,
    ):
        await runtime.submit("demo", "main", "request-1", ASK)
        stop = await until(runtime, "turn.waiting", "turn.succeeded", "turn.failed")
        if stop.type != "turn.waiting":
            raise SystemExit(f"模型没有去发信（{stop.type}），再跑一次试试。")
        (card,) = (await runtime.snapshot("demo")).interactions
        letter = card["prompt"]["arguments"]
        body = " ".join(letter["body"].split())
        print(f"2. 确认卡：发给 {letter['to']} 吗？「{body}」")
        print(f"   这时发出去了 {len(outbox.sent)} 封")

    print("3. 程序关掉，再用同一个数据目录打开")
    async with (
        SQLiteStore(folder, Clock()) as store,
        Runtime(store, ChatAgent(model, [MAIL]), outbox, Policy()) as runtime,
    ):
        (card,) = (await runtime.snapshot("demo")).interactions
        print(f"   确认卡还在，发出去了 {len(outbox.sent)} 封")

        print("4. 主人点「OK，去做」，网络不好又点了一次")
        for _ in range(2):
            await runtime.respond(card["id"], "click-1", {"decision": "approve"})
        await until(runtime, "turn.succeeded", "turn.failed")
        print(f"   发出去了 {len(outbox.sent)} 封")

        events = await store.events_after("demo", 0)
        said = [e for e in events if e.type == "message.committed"][-1]
        text = "".join(b.get("text", "") for b in said.data["content"])
        print(f"5. DQX 说：{' '.join(text.split())}")
        print("\n事件库里记下的经过：")
        for event in events:
            print(f"   {event.id:>3}  {event.type}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="DQX 最小演示")
    parser.add_argument("--real", action="store_true", help="用真模型")
    real = parser.parse_args().real
    with TemporaryDirectory(prefix="dqx-demo-") as folder:
        if not real:
            return await demo(Script(), Path(folder))
        key = os.getenv("DQX_MODEL_API_KEY")
        if not key:
            raise SystemExit("--real 需要先设置环境变量 DQX_MODEL_API_KEY")
        base = os.getenv("DQX_MODEL_BASE_URL", "https://api.deepseek.com/anthropic")
        name = os.getenv("DQX_MODEL", "deepseek-flash")
        async with httpx.AsyncClient(timeout=60) as http:
            await demo(Client(http, base, key, name), Path(folder))


if __name__ == "__main__":
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
