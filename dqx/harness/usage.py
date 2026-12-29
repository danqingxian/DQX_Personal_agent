"""Estimate spend from the provider's wire counters. UTC days are shared by all sessions."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from dqx.runtime.events import select
from dqx.runtime.store import SQLiteStore


@dataclass(frozen=True)
class Rates:
    # USD per million tokens. Configurable because an endpoint alias is not a tariff.
    input: float = 0.30
    cached: float = 0.006
    output: float = 1.20

    def charge(self, model: str, usage: dict[str, int]) -> dict[str, Any]:
        read = usage.get("cache_read_input_tokens", 0)
        write = usage.get("cache_creation_input_tokens", 0)
        fresh = usage.get("input_tokens", 0) + write
        output = usage.get("output_tokens", 0)
        amount = fresh * self.input + read * self.cached + output * self.output
        return {
            "model": model,
            "input_tokens": fresh + read,
            "output_tokens": output,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write,
            "cost_usd": round(amount / 1_000_000, 12),
        }


def total(calls: Iterable[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cost_usd": 0.0,
    }
    n = 0
    for n, call in enumerate(calls, 1):
        for key in result:
            result[key] += call[key]
    result["calls"] = n
    result["cost_usd"] = round(result["cost_usd"], 12)
    return result


@dataclass(frozen=True)
class Usage:
    store: SQLiteStore
    daily_usd: float | None = None

    async def daily(self, at: float | None = None) -> dict[str, Any]:
        now = self.store.clock.now() if at is None else at
        start = now - now % 86400
        return await self.store.transaction(
            lambda db: total(
                json.loads(row["data"])
                for row in select(db, "model.called", since=start, before=start + 86400)
            ),
            read=True,
        )

    async def exhausted(self) -> bool:
        return (
            self.daily_usd is not None
            and (await self.daily())["cost_usd"] >= self.daily_usd
        )
