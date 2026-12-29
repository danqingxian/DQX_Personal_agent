import json
from dataclasses import dataclass
from typing import Any

from dqx.harness.usage import Rates, Usage
from dqx.model.client import Model, ModelError, Reply, model_name

from .commands import emit


@dataclass
class Quarantine:
    model: Model
    usage: Usage
    rates: Rates

    async def ask(
        self, session: str, thread: str, prompt: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        if await self.usage.exhausted():
            raise ModelError("Daily budget reached")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": json.dumps(data, ensure_ascii=False)}
                ],
            }
        ]
        reply = None
        partial: dict[str, int] = {}
        try:
            async for part in self.model.stream(prompt, messages):
                if isinstance(part, Reply):
                    reply = part
        except ModelError as exc:
            partial = exc.usage
            raise
        finally:
            store = self.usage.store
            totals = self.rates.charge(
                model_name(self.model),
                reply.usage if reply else partial,
            )
            if not reply:
                totals["failed"] = True
                totals["usage_unknown"] = (
                    not {"input_tokens", "output_tokens"} <= partial.keys()
                )
            await store.transaction(
                lambda db: emit(
                    db,
                    session,
                    thread,
                    "model.called",
                    totals | {"internal": True},
                    store.clock.now(),
                )
            )
        if not reply or reply.stop_reason != "end_turn":
            raise ModelError("Incomplete verdict")
        result = json.loads(
            "".join(b["text"] for b in reply.content if b["type"] == "text")
        )
        if not isinstance(result, dict):
            raise TypeError("Expected verdict object")
        return result
