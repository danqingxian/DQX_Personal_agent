import asyncio
from dataclasses import dataclass

from dqx.harness.agent import ModelCalls
from dqx.harness.usage import Usage
from dqx.model.client import ModelError
from dqx.runtime.types import Run


@dataclass
class Writer:
    calls: ModelCalls
    usage: Usage
    slots: asyncio.Semaphore

    async def write(self, run: Run, prompt: str) -> str:
        async with self.slots:
            if await self.usage.exhausted():
                raise ModelError(
                    "今天的模型用量已达上限，请在 UTC 零点后再试。",
                    retryable=False,
                    code="daily_budget",
                )
            reply = await self.calls(
                run,
                "",
                [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
                preview=False,
            )
        return "".join(b["text"] for b in reply.content if b["type"] == "text")
