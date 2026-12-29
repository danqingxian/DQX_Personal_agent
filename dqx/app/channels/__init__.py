from dataclasses import dataclass
from typing import Protocol

from dqx.runtime.store import SQLiteStore

from .. import outbox


class Channel(Protocol):
    async def drain(self) -> int: ...


@dataclass
class Web:
    store: SQLiteStore

    async def drain(self) -> int:
        return await outbox.drain(self.store)
