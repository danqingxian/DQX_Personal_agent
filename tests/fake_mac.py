"""A Mac for the computer tests and `evals/computers.py`: a real `dqx.link.Device` that
says hello with a manifest and keeps its work log in memory, counting each execution."""

import asyncio
import hashlib
import json
import secrets
from typing import Any

from dqx.link.device import Device, Offline, RemoteError
from dqx.link.keys import Identity, b64u, device_id, generate
from dqx.link.pairing import Offer

FAST = (0.02, 0.1)

NOOP: dict[str, Any] = {
    "name": "noop",
    "description": "Do nothing and answer ok; measures the round trip to the Mac.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "replay": "safe",
    "rule": {
        "clean": "allow",
        "tainted": "allow",
        "outward": False,
        "reads_external": False,
    },
}


def manifest(*tools: dict[str, Any]) -> dict[str, Any]:
    return {
        "v": 1,
        "name": "MacBook",
        "tools": list(tools),
        "runners": [{"id": "codex", "available": True, "hint": ""}],
    }


class FakeMac:
    """Runs every tool on its manifest by answering ok. While `hold` is set, the answer
    to a work.start waits for it after the work is recorded, so a test can drop the
    tunnel between the execution and the answer. `code` is the pairing code to send,
    usually the offer's; None for a Mac that is already paired."""

    def __init__(
        self,
        offer: Offer,
        *,
        tools: tuple[dict[str, Any], ...] = (NOOP,),
        identity: Identity | None = None,
        token: str | None = None,
        code: str | None = None,
    ) -> None:
        self.offer = offer
        self.identity = identity or generate()
        self.token = token or b64u(secrets.token_bytes(32))
        self.id = device_id(self.identity.public)
        self.manifest = manifest(*tools)
        self.statuses: list[str] = []
        self.started: list[str] = []
        self.executions = 0
        self.log: dict[str, dict[str, Any]] = {}
        self.hold: asyncio.Event | None = None
        self.refused: RemoteError | None = None
        self._calls: set[asyncio.Task[None]] = set()
        self.device = Device(
            offer.server,
            self.identity,
            self.token,
            offer.host,
            offer.key,
            self.handle,
            self._status,
            name="MacBook",
            code=code,
            retry=FAST,
        )

    def again(self, code: str | None = None) -> "FakeMac":
        """The same Mac with the same key, as its program starts again."""
        return FakeMac(
            self.offer,
            tools=tuple(self.manifest["tools"]),
            identity=self.identity,
            token=self.token,
            code=code,
        )

    async def run(self) -> None:
        await self.device.run()

    async def handle(
        self, peer: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        match method:
            case "work.start":
                return await self._start(params)
            case "work.get" | "work.cancel":
                return self.log.get(params["id"], {"state": "missing"})
        raise RemoteError("UNKNOWN_METHOD", method)

    async def _start(self, params: dict[str, Any]) -> dict[str, Any]:
        work, asked = params["id"], params["params"]
        digest = hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()
        self.started.append(work)
        if work in self.log:
            if self.log[work]["digest"] != digest:
                raise RemoteError("CONFLICT", "Same id, other params")
            return _answer(self.log[work])
        if asked["name"] not in {tool["name"] for tool in self.manifest["tools"]}:
            raise RemoteError("UNKNOWN_TOOL", asked["name"])
        self.executions += 1
        self.log[work] = {
            "digest": digest,
            "state": "done",
            "result": {"content": "ok", "is_error": False},
        }
        if self.hold is not None:
            await self.hold.wait()
        return _answer(self.log[work])

    async def revoke(self) -> dict[str, Any]:
        """What "断开这台电脑" sends before forgetting the key."""
        return await self.device.call("computer.revoke", {}, 5)

    def _status(self, status: str) -> None:
        self.statuses.append(status)
        if status == "online":
            task = asyncio.create_task(self._hello())
            self._calls.add(task)
            task.add_done_callback(self._calls.discard)

    async def _hello(self) -> None:
        try:
            await self.device.call("computer.hello", {"manifest": self.manifest}, 5)
        except RemoteError as error:
            self.refused = error
        except Offline:
            # The tunnel ended under the hello; the next one says hello again.
            return


def _answer(entry: dict[str, Any]) -> dict[str, Any]:
    return {"state": entry["state"], "result": entry["result"]}
