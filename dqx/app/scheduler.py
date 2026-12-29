import asyncio
import logging
from collections.abc import Callable, Coroutine

import httpx

from dqx.harness.memory import Memory
from dqx.runtime.runtime import Runtime

from . import delegation
from .channels import Channel, Web
from .feedback import expire
from .plan_tools import review_due
from .timers import fire_due


class Scheduler:
    def __init__(
        self,
        runtime: Runtime,
        memory: Memory,
        poll: Callable[[], Coroutine[object, object, None]] | None = None,
        channel: Channel | None = None,
        knock: Callable[[], Coroutine[object, object, None]] | None = None,
    ) -> None:
        self.poll = poll
        self.web: Channel = Web(memory.store)
        self.channel = channel
        self.knock = knock
        self.runtime = runtime
        self.memory = memory
        self.store = memory.store
        self._day: int | None = None

    async def tick(self) -> None:
        if delegation.observe in self.store.observers and await delegation.drain(
            self.store
        ):
            self.runtime.wake()
        if await fire_due(self.store) + await review_due(self.store):
            self.runtime.wake()
        await self.web.drain()
        await expire(self.memory)
        day = int(self.store.clock.now() // 86400)
        if self._day != day:
            if await self.memory.list():
                await self.runtime.submit(
                    "_maintenance",
                    "consolidate",
                    f"day-{day}",
                    "Consolidate active memories",
                )
            self._day = day

    async def send(self, channel: Channel) -> None:
        while True:
            try:
                await channel.drain()
            except (httpx.HTTPError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "Channel unavailable: %s", type(exc).__name__
                )
                await asyncio.sleep(20)
            await asyncio.sleep(1)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            if self.channel:
                group.create_task(self.send(self.channel))
            polling = knocking = None
            while True:
                await self.tick()
                # A slow push service must not hold up reminders.
                if self.knock and (not knocking or knocking.done()):
                    knocking = group.create_task(self.knock())
                if self.poll and (not polling or polling.done()):
                    polling = group.create_task(self.poll())
                await asyncio.sleep(1)
