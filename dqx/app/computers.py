"""The owner's computers: who may pair, what each one offers, and whether it is there.

State is a fold over events in session `_computers`, one thread per device:
`computer.paired`, `computer.manifest` (written only when it changes) and
`computer.revoked`. The one-time pairing code lives in memory only, so a restart
closes it. DQX is the link's host: it answers the computers' calls and calls them.
"""

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable
from typing import Any

from dqx.hands.remote import Mac
from dqx.link.host import Host, Offline, RemoteError
from dqx.link.keys import Identity, b64u, device_id, load_or_create, unb64u
from dqx.link.pairing import Offer, PairingCode, pairing_uri
from dqx.runtime.events import emit, select
from dqx.runtime.interactions import expire_approvals
from dqx.runtime.runtime import Runtime
from dqx.runtime.signals import command
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import Replay, ResourceMissing, Turn

from . import outbox
from .config import Link

type Data = dict[str, Any]

SESSION = "_computers"
KINDS = ("computer.paired", "computer.manifest", "computer.revoked")

# The manifest is copied into every turn.queued of a bot bound to the computer.
MAX_MANIFEST = 64 * 1024
MAX_TOOLS = 32
MAX_RUNNERS = 8
_TOOL = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RUNNER = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_ACTIONS = ("allow", "ask", "deny")
_REPLAYS = tuple(replay.value for replay in Replay)


class LinkUnavailable(Exception):
    """No relay is configured, so nothing can pair."""


def definitions(db: sqlite3.Connection) -> dict[str, Data]:
    """Every computer ever paired, by device id, folded from its events."""
    computers: dict[str, Data] = {}
    for row in select(db, *KINDS, session=SESSION):
        data = json.loads(row["data"])
        if row["type"] == "computer.paired":
            computers[data["id"]] = {
                "id": data["id"],
                "key": data["key"],
                "name": data["name"],
                "paired_at": row["at"],
                "manifest": None,
                "revoked": False,
            }
        elif row["type"] == "computer.manifest":
            computers[data["id"]]["manifest"] = data["manifest"]
        else:
            computers[data["id"]]["revoked"] = True
    return computers


def _refuse(why: str) -> RemoteError:
    return RemoteError("INVALID_MANIFEST", why)


def check_manifest(manifest: object, reserved: frozenset[str]) -> Data:
    """The manifest if it follows the contract; otherwise RemoteError INVALID_MANIFEST
    saying why. `reserved` are DQX's own tool names, which a computer may not reuse.

    The gate builds a Rule from each tool's rule as it stands, so the rule must have
    exactly its four columns, with the actions and booleans the gate understands."""
    if not isinstance(manifest, dict) or set(manifest) != {
        "v",
        "name",
        "tools",
        "runners",
    }:
        raise _refuse("A manifest has exactly v, name, tools and runners")
    if len(json.dumps(manifest)) > MAX_MANIFEST:
        raise _refuse(f"The manifest is larger than {MAX_MANIFEST} bytes")
    if type(manifest["v"]) is not int or manifest["v"] != 1:
        raise _refuse("DQX reads manifest version 1")
    if not _text(manifest["name"], 64):
        raise _refuse("The computer's name must be 1 to 64 characters")
    tools, runners = manifest["tools"], manifest["runners"]
    if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
        raise _refuse(f"tools must be a list of at most {MAX_TOOLS}")
    names = [_check_tool(tool, reserved) for tool in tools]
    if len(set(names)) != len(names):
        raise _refuse("Two tools have the same name")
    if not isinstance(runners, list) or len(runners) > MAX_RUNNERS:
        raise _refuse(f"runners must be a list of at most {MAX_RUNNERS}")
    ids = [_check_runner(runner) for runner in runners]
    if len(set(ids)) != len(ids):
        raise _refuse("Two runners have the same id")
    return manifest


def _check_tool(tool: object, reserved: frozenset[str]) -> str:
    if not isinstance(tool, dict) or set(tool) != {
        "name",
        "description",
        "input_schema",
        "replay",
        "rule",
    }:
        raise _refuse(
            "A tool has exactly name, description, input_schema, replay and rule"
        )
    name = tool["name"]
    if not isinstance(name, str) or not _TOOL.fullmatch(name):
        raise _refuse(f"Invalid tool name {name!r}")
    if name in reserved:
        raise _refuse(f"{name} is one of DQX's own tools")
    if not _text(tool["description"], 1024):
        raise _refuse(f"{name}: the description must be 1 to 1024 characters")
    schema = tool["input_schema"]
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise _refuse(f"{name}: input_schema must be a JSON schema of type object")
    if tool["replay"] not in _REPLAYS:
        raise _refuse(f"{name}: replay must be one of {', '.join(_REPLAYS)}")
    rule = tool["rule"]
    if (
        not isinstance(rule, dict)
        or set(rule) != {"clean", "tainted", "outward", "reads_external"}
        or rule["clean"] not in _ACTIONS
        or rule["tainted"] not in _ACTIONS
        or type(rule["outward"]) is not bool
        or type(rule["reads_external"]) is not bool
    ):
        raise _refuse(
            f"{name}: rule needs clean and tainted (allow, ask or deny), "
            "outward and reads_external (true or false)"
        )
    return name


def _check_runner(runner: object) -> str:
    if (
        not isinstance(runner, dict)
        or set(runner) != {"id", "available", "hint"}
        or not isinstance(runner["id"], str)
        or not _RUNNER.fullmatch(runner["id"])
        or type(runner["available"]) is not bool
        or not isinstance(runner["hint"], str)
        or len(runner["hint"]) > 400
    ):
        raise _refuse("A runner is {id, available, hint} with a short hint")
    return runner["id"]


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def _revoke(db: sqlite3.Connection, device: str, by: str, now: float) -> int:
    known = definitions(db).get(device)
    if known is None or known["revoked"]:
        raise ResourceMissing(device)
    expire_approvals(db, "computer:" + device, now)
    return emit(db, SESSION, device, "computer.revoked", {"id": device, "by": by}, now)


class Computers:
    """DQX's end of the link to the owner's computers. It is the link's Pairing and
    handler, and tells turns waiting on `computer:<id>` when that computer says hello,
    finishes work, goes offline or is revoked."""

    def __init__(
        self,
        store: SQLiteStore,
        link: Link | None,
        reserved: frozenset[str],
        *,
        retry: tuple[float, float] = (1, 60),
    ) -> None:
        """`link` is None when no relay is configured. `reserved` are DQX's own tool
        names, which no manifest may reuse."""
        self._store = store
        self._link = link
        self._reserved = reserved
        self._retry = retry
        self._code = PairingCode(store.clock.now)
        # The fold, kept in memory because the link asks who is paired synchronously.
        self._known: dict[str, Data] = {}
        # Devices that said hello on their current tunnel; only these count as online.
        self._online: set[str] = set()
        # Bumped whenever a device's tunnel opens or ends, so a hello that finishes
        # after its tunnel was replaced does not mark the new one online.
        self._tunnels: dict[str, int] = {}
        self._versions: dict[str, int] = {}
        self._offline: asyncio.Queue[str] = asyncio.Queue()
        self._stops = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop
        self._identity: Identity | None = None
        self._host: Host | None = None
        self._runtime: Runtime | None = None

    async def setup(self, runtime: Runtime) -> None:
        """Load the fold, watch turn.queued, and prepare the Host. Call after the bot
        directory is set up, because the observer reads the queued bot, and before the
        runtime starts claiming turns."""
        self._runtime = runtime
        self._loop = asyncio.get_running_loop()
        self._known = await self._store.transaction(definitions, read=True)
        self._store.observers.append(self.observe)
        if self._link is not None:
            identity, token = await asyncio.to_thread(load_or_create, self._link.key)
            self._identity = identity
            self._host = Host(
                self._link.relay,
                identity,
                token,
                self,
                self._handle,
                self._status,
                name="dqx",
                retry=self._retry,
            )

    async def run(self) -> None:
        """Keep DQX on the relay until cancelled, and signal the turns waiting on a
        computer whose tunnel ended. Only for a configured relay."""
        if self._host is None:
            raise LinkUnavailable
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._host.run())
            self._stops.set()
            tasks.create_task(self._send_stops())
            while True:
                await self._changed(await self._offline.get())

    def _queue_stop(self, db: sqlite3.Connection, turn: Turn) -> None:
        step = select(db, "harness.dispatched", turn=turn.id, latest=True).fetchone()
        if step is None:
            return
        key = f"stop:{step['id']}"
        if db.execute("SELECT 1 FROM outbox WHERE id=?", (key,)).fetchone():
            return
        outbox.queue(db, turn.session, key, "computer", step["id"], turn.updated_at)
        # This observer runs on the writer thread. The read it wakes queues behind
        # this transaction, so a rollback never sends a cancellation.
        self._loop.call_soon_threadsafe(self._stops.set)

    async def _send_stops(self) -> None:
        while True:
            await self._stops.wait()
            self._stops.clear()
            rows = await self._store.transaction(
                lambda db: outbox.pending(db, "computer", self._store.clock.now()),
                read=True,
            )
            for row in rows:
                step = json.loads(row["data"])
                device = step["device"]
                if self.revoked(device):
                    state = "revoked"
                elif not self.online(device):
                    continue  # hello wakes this worker, also after a server restart
                else:
                    try:
                        result = await self.call(
                            device,
                            "work.cancel",
                            {"id": step["id"], "kind": "codex"},
                            10,
                        )
                        value = result.get("state")
                        state = value if isinstance(value, str) else "INVALID_RESPONSE"
                    except (TimeoutError, Offline):
                        state = "offline"
                    except RemoteError as error:
                        state = error.code
                    # A transient transport error is not a receipt.
                    if state not in {"stopped", "done", "lost"} and (
                        self._store.clock.now() < step["deadline"]
                    ):
                        self._loop.call_later(5, self._stops.set)
                        continue
                await self._finish_stop(row["id"], step, state)

    async def _finish_stop(self, key: str, step: Data, state: str) -> None:
        def record(db: sqlite3.Connection) -> None:
            event = emit(
                db,
                SESSION,
                step["device"],
                "computer.cancel",
                step | {"state": state},
                self._store.clock.now(),
            )
            db.execute("UPDATE outbox SET delivered=? WHERE id=?", (event, key))

        await self._store.transaction(record)

    def pair(self) -> Data:
        """A new one-time code and the URI carrying it; any code already open stops
        working. Returns {uri, expires_at}."""
        if self._link is None or self._identity is None:
            raise LinkUnavailable
        code, expires_at = self._code.open()
        key = self._identity.public
        offer = Offer(self._link.public, device_id(key), key, code, "dqx")
        return {"uri": pairing_uri(offer), "expires_at": expires_at}

    async def revoke(self, request_id: str, device: str) -> Data:
        """The owner revokes a computer: its key stops working and its tunnel closes.
        Deduplicated by request id like every owner command."""
        receipt = await self._commit(
            lambda db, now: command(
                db,
                SESSION,
                request_id,
                {"computer": device},
                now,
                lambda: _revoke(db, device, "owner", now),
            )
        )
        self._online.discard(device)
        if self._host is not None:
            # After the fold changed, so its reconnect meets NOT_PAIRED and stops.
            self._host.drop(device)
        await self._changed(device)
        return {"computer": receipt["id"], "revoked": True}

    async def all(self) -> list[Data]:
        """The paired computers that are not revoked, as the settings page lists them."""
        return [
            {
                "id": known["id"],
                "name": known["name"],
                "online": self.online(known["id"]),
                "paired_at": known["paired_at"],
                "tools": [tool["name"] for tool in _manifest(known)["tools"]],
                "runners": _manifest(known)["runners"],
            }
            for known in self._known.values()
            if not known["revoked"]
        ]

    def mac(self, device: str) -> Mac:
        return Mac(self, device)

    def version(self, device: str) -> int:
        """Grows each time the device says hello, finishes work, goes offline or is
        revoked."""
        return self._versions.get(device, 0)

    def revoked(self, device: str) -> bool:
        known = self._known.get(device)
        return known is not None and known["revoked"]

    def online(self, device: str) -> bool:
        """Connected, and said hello on this tunnel."""
        return (
            device in self._online
            and not self.revoked(device)
            and self._host is not None
            and self._host.online(device)
        )

    async def call(
        self,
        device: str,
        method: str,
        params: Data,
        timeout: float,  # noqa: ASYNC109 - every call over the link names its bound
    ) -> Data:
        if self._host is None:
            raise Offline("No relay is configured")
        if self.revoked(device):
            raise Offline("Pairing revoked")
        return await self._host.call(device, method, params, timeout)

    def observe(
        self, db: sqlite3.Connection, turn: Turn, kind: str, data: Data
    ) -> None:
        """Copy the bound computer's tools into turn.queued, next to the bot. The gate
        and recovery judge the turn's calls by this copy, not by the computer's latest
        manifest."""
        if kind == "interaction.requested" and data["kind"] == "approval":
            # Check the pairing in the writer transaction: a reply may have
            # crossed revocation on its way back from the Mac.
            step = select(
                db, "harness.dispatched", turn=turn.id, latest=True
            ).fetchone()
            if step is not None:
                dispatched = json.loads(step["data"])
                device = dispatched["device"]
                data["prompt"]["scope"] = "computer:" + device
                limit = (
                    turn.updated_at
                    if definitions(db)[device]["revoked"]
                    else dispatched["deadline"]
                )
                data["deadline"] = min(data["deadline"], limit)
            return
        if kind in {"turn.failed", "turn.cancelled"} or (
            kind == "signal.received" and data["kind"] == "cancel"
        ):
            self._queue_stop(db, turn)
            return
        bot = data.get("bot")
        if kind != "turn.queued" or not bot or bot["computer"] is None:
            return
        known = definitions(db).get(bot["computer"])
        tools = []
        if (
            known is not None
            and not known["revoked"]
            and known["manifest"] is not None
            and bot["harness"] == "dqx"
        ):
            tools = known["manifest"]["tools"]
        data["computer"] = {"id": bot["computer"], "tools": tools}

    def admits(self, device: str, key: bytes) -> bool:
        known = self._known.get(device)
        if known is not None:
            # Revoked stays refused even while a code is open.
            return not known["revoked"] and unb64u(known["key"]) == key
        return self._code.is_open()

    async def authorize(self, device: str, key: bytes, hello: dict[str, str]) -> bool:
        if device in self._known:
            return self.admits(device, key)
        if not self._code.take(hello.get("pairingCode")):
            return False
        name = hello.get("name") or "Mac"
        await self._commit(
            lambda db, now: emit(
                db,
                SESSION,
                device,
                "computer.paired",
                {"id": device, "key": b64u(key), "name": name},
                now,
            )
        )
        return True

    async def _handle(self, device: str, method: str, params: Data) -> Data:
        known = self._known.get(device)
        if known is None or known["revoked"]:
            raise RemoteError("NOT_PAIRED", "This computer is not paired with DQX")
        match method:
            case "computer.hello":
                await self._hello(device, params.get("manifest"))
            case "work.done":
                await self._changed(device)
            case "work.progress":
                # A hint for jobs, which run on the Mac only from a later step.
                pass
            case "computer.revoke":
                await self._revoked_by_computer(device)
            case _:
                raise RemoteError("UNKNOWN_METHOD", f"DQX does not answer {method}")
        return {}

    async def _hello(self, device: str, manifest: object) -> None:
        manifest = check_manifest(manifest, self._reserved)
        tunnel = self._tunnels.get(device, 0)

        def record(db: sqlite3.Connection, now: float) -> None:
            if definitions(db)[device]["manifest"] != manifest:
                emit(
                    db,
                    SESSION,
                    device,
                    "computer.manifest",
                    {"id": device, "manifest": manifest},
                    now,
                )

        await self._commit(record)
        if self._tunnels.get(device, 0) == tunnel:
            self._online.add(device)
        await self._changed(device)

    async def _revoked_by_computer(self, device: str) -> None:
        await self._commit(lambda db, now: _revoke(db, device, "computer", now))
        self._online.discard(device)
        host = self._host
        answering = asyncio.current_task()
        if host is not None and answering is not None:
            # This handler runs inside the task that sends its answer. Close the
            # tunnel once the answer is out, so the Mac hears that it went through.
            answering.add_done_callback(lambda _: host.drop(device))
        await self._changed(device)

    def _status(self, device: str, online: bool) -> None:
        # A new tunnel needs its own hello; Host replaces a tunnel without first
        # reporting the old one ended, so treat both directions the same.
        self._tunnels[device] = self._tunnels.get(device, 0) + 1
        if device in self._online:
            self._online.discard(device)
            self._offline.put_nowait(device)

    async def _changed(self, device: str) -> None:
        self._versions[device] = self._versions.get(device, 0) + 1
        if self.online(device) or self.revoked(device):
            self._stops.set()
        if self._runtime is None:
            raise RuntimeError("Computers.setup() was not called")
        await self._runtime.signal(f"computer:{device}")

    async def _commit[T](self, write: Callable[[sqlite3.Connection, float], T]) -> T:
        """Run `write` in one transaction and refresh the fold from the same one."""

        def apply(db: sqlite3.Connection) -> tuple[T, dict[str, Data]]:
            return write(db, self._store.clock.now()), definitions(db)

        result, self._known = await self._store.transaction(apply)
        return result


def _manifest(known: Data) -> Data:
    return known["manifest"] or {"tools": [], "runners": []}
