"""The program on the owner's Mac. It keeps one link to DQX, tells DQX after every
handshake what this Mac offers, and does the work DQX asks for: its own tools, and the
steps of DQX's Codex bots. A repeated ask with the same work id is answered from the Mac's
log instead of doing the work again."""

import asyncio
import hashlib
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dqx.link.device import Device, Offline, RemoteError
from dqx.link.keys import Identity, b64u, load_or_create, unb64u
from dqx.link.pairing import parse_pairing_uri
from dqx.link.relay import Clock, SystemClock, within
from dqx.link.system import lock
from dqx.runtime.crash import crashpoint

from .codex import Codex, Interrupted, InvalidStep, Setup
from .codex import check as check_step
from .log import Log, Work

type Params = dict[str, Any]

MAX_WAIT = 60.0
# How long the Mac waits for DQX to answer one of its own calls.
CALL = 15.0
BUSY = "另一个 DQX 电脑程序正在运行。"

log = logging.getLogger(__name__)


def default_home() -> Path:
    """`$DQX_COMPUTER_HOME`, or the app's own folder in this account."""
    configured = os.environ.get("DQX_COMPUTER_HOME")
    if configured:
        return Path(configured)
    if sys.platform == "win32":
        # Windows lets only this account and administrators read it.
        return Path.home() / "AppData/Local/DQX/computer"
    return Path.home() / "Library/Application Support/DQX/computer"


@dataclass(frozen=True)
class DQX:
    """The DQX this Mac is paired with, from the pairing URI."""

    server: str
    host: str
    key: bytes
    name: str


class Home:
    """The program's folder: the device key, the pairing and the work log."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.identity = path / "identity.json"
        self.pairing = path / "pairing.json"
        self.log = path / "log.sqlite"
        self.lock = path / "lock"

    def prepare(self) -> None:
        """Create the folder, readable by the owner only."""
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.chmod(0o700)

    def dqx(self) -> DQX | None:
        """The paired DQX, or None before pairing and after forgetting."""
        try:
            saved = json.loads(self.pairing.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return DQX(saved["server"], saved["host"], unb64u(saved["key"]), saved["name"])

    def pair(self, dqx: DQX) -> None:
        data = {"server": dqx.server, "host": dqx.host, "key": b64u(dqx.key)}
        _write_private(self.pairing, data | {"name": dqx.name})

    def forget(self) -> None:
        """Delete the pairing and the key. A revoked key can never connect again, so a new
        pairing starts from a new key."""
        self.pairing.unlink(missing_ok=True)
        self.identity.unlink(missing_ok=True)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the folder for one command; raises Busy if another program holds it. Two
        programs on one folder would connect as the same Mac and push each other off the
        relay, or one would delete the key under the other."""
        descriptor = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                lock(descriptor)
            except BlockingIOError:
                raise Busy(BUSY) from None
            yield
        finally:
            # Closing releases the lock; so does the process ending, however it ends.
            os.close(descriptor)


class PairingFailed(Exception):
    """Pairing did not finish; the message is for the owner."""


class Busy(Exception):
    """Another program holds this Mac's folder; the message is for the owner."""


@dataclass(frozen=True)
class Tool:
    """A tool in the manifest and what runs it."""

    definition: Params
    run: Callable[[Params], Awaitable[Params]]


@dataclass(frozen=True)
class _Plan:
    """One piece of work, ready to run."""

    # The short description the log keeps instead of the params.
    what: str
    run: Callable[[], Awaitable[Params]]
    # Whether a row the last program left unfinished may run again.
    again: bool


async def _noop(arguments: Params) -> Params:
    return {"content": "ok", "is_error": False}


TOOLS: Mapping[str, Tool] = {
    "noop": Tool(
        {
            "name": "noop",
            "description": "什么都不做，回一句 ok。用来量 DQX 到这台电脑的往返时间。",
            "input_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "replay": "safe",
            "rule": {
                "clean": "allow",
                "tainted": "allow",
                "outward": False,
                "reads_external": False,
            },
        },
        _noop,
    )
}


class Program:
    """The Device, plus the work DQX asks for over it."""

    def __init__(
        self,
        home: Home,
        report: Callable[[str], None],
        *,
        tools: Mapping[str, Tool] = TOOLS,
        codex: Setup | None = None,
        clock: Clock | None = None,
        now: Callable[[], float],
        retry: tuple[float, float] = (1, 60),
        name: str = "Mac",
    ) -> None:
        """`report` gets each status the owner should see: connecting, online, offline,
        refused, revoked or unpaired. `codex` says how to start codex-acp; by default it
        is looked up on this Mac. `now` is the wall clock for the log. `name` is what DQX
        lists; it is not the host name, which DQX would keep for good."""
        self._home = home
        self._report = report
        self._tools = tools
        self._setup = codex or Setup.find(home.path)
        self._codex: Codex | None = None
        self._clock = clock or SystemClock()
        self._now = now
        self._retry = retry
        self._name = name[:64]
        self._status = ""
        self._device: Device | None = None
        self._log: Log | None = None
        self._lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._ended: dict[str, asyncio.Event] = {}
        self._stopping: set[str] = set()
        self._handshaken = asyncio.Event()
        self._greeted = asyncio.Event()
        self._greeting: asyncio.Task[None] | None = None
        self._hints: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        """Serve DQX until it revokes this Mac. Returns at once if the Mac is not paired.
        Raises Busy."""
        with self._home.locked():
            dqx = self._home.dqx()
            if dqx is None:
                self._say("unpaired")
                return
            identity, token = load_or_create(self._home.identity)
            self._log = Log(self._home.log, self._now)
            lost = await self._log.open()
            if lost:
                log.info("Marked %d unfinished works as lost", len(lost))
            self._codex = Codex(self._setup, self._log)
            try:
                self._device = self._connect(dqx, identity, token, self._serve)
                await self._device.run()
            finally:
                await self._stop()
                await self._codex.close()
                await self._log.close()
        # Revoked. The relay says so in a frame nobody signs, so a relay could lie: keep
        # the key and the pairing, and leave deleting them to the owner (`forget`).

    async def pair(self, uri: str, timeout: float = 60) -> None:  # noqa: ASYNC109 - the owner waits on it
        """Pair with the DQX named in `uri`. Raises PairingFailed or Busy."""
        with self._home.locked():
            await self._pair(uri, timeout)

    async def _pair(self, uri: str, timeout: float) -> None:  # noqa: ASYNC109
        if self._home.dqx() is not None:
            raise PairingFailed(
                "这台电脑已经配对了。要换一个 DQX，先「断开这台电脑」。"
            )
        try:
            offer = parse_pairing_uri(uri.strip())
        except ValueError:
            raise PairingFailed(
                "这不是 DQX 的配对链接。到 DQX 的设置里复制完整的链接。"
            ) from None
        dqx = DQX(offer.server, offer.host, offer.key, offer.name)
        identity, token = load_or_create(self._home.identity)
        device = self._connect(dqx, identity, token, _refuse, code=offer.code)
        running = asyncio.create_task(device.run())
        # A finished handshake means DQX took the code; the hello can wait for `run`.
        online = asyncio.create_task(self._handshaken.wait())
        try:
            with suppress(TimeoutError):
                await within(
                    self._clock,
                    timeout,
                    asyncio.wait(
                        {running, online}, return_when=asyncio.FIRST_COMPLETED
                    ),
                )
            # Read before stopping the device, which takes it offline.
            paired, rejected = self._handshaken.is_set(), self._status == "revoked"
        finally:
            await _end(running, online)
            await self._stop()
        if paired:
            self._home.pair(dqx)
            return
        if rejected:
            raise PairingFailed(
                "DQX 没认这个配对码：可能输错了、过期了或者已经用过。"
                "到 DQX 的设置里重新生成一个。"
            )
        raise PairingFailed("连不上 DQX。看看 DQX 是否在线；配对链接 10 分钟内有效。")

    async def forget(self, timeout: float = 10) -> bool:  # noqa: ASYNC109 - the owner waits on it
        """Ask DQX to revoke this Mac if DQX answers within `timeout`, then delete the key
        and the pairing either way. Returns whether DQX was told. Raises Busy."""
        with self._home.locked():
            return await self._forget(timeout)

    async def _forget(self, timeout: float) -> bool:  # noqa: ASYNC109
        dqx = self._home.dqx()
        told = False
        if dqx is not None and self._home.identity.exists():
            identity, token = load_or_create(self._home.identity)
            self._device = self._connect(dqx, identity, token, _refuse)
            running = asyncio.create_task(self._device.run())
            # The device ends at once if DQX already revoked this Mac; no need to wait.
            greeted = asyncio.create_task(self._greeted.wait())
            try:
                with suppress(TimeoutError):
                    await within(
                        self._clock,
                        timeout,
                        asyncio.wait(
                            {running, greeted}, return_when=asyncio.FIRST_COMPLETED
                        ),
                    )
                if self._greeted.is_set():
                    told = await self._revoke()
            finally:
                await _end(running, greeted)
                await self._stop()
        self._home.forget()
        return told

    async def manifest(self) -> Params:
        """What this Mac offers, sent in `computer.hello`."""
        return {
            "v": 1,
            "name": self._name,
            "tools": [tool.definition for tool in self._tools.values()],
            "runners": [self._setup.runner()],
        }

    # The link

    def _connect(
        self,
        dqx: DQX,
        identity: Identity,
        token: str,
        handle: Callable[[str, str, Params], Awaitable[Params]],
        code: str | None = None,
    ) -> Device:
        return Device(
            dqx.server,
            identity,
            token,
            dqx.host,
            dqx.key,
            handle,
            self._on_status,
            name=self._name,
            code=code,
            retry=self._retry,
            clock=self._clock,
        )

    def _on_status(self, status: str) -> None:
        if self._greeting is not None:
            self._greeting.cancel()
            self._greeting = None
        self._greeted.clear()
        if status == "online":
            self._handshaken.set()
            # DQX counts the Mac as online only once it has the manifest.
            self._greeting = asyncio.create_task(self._greet())
            return
        self._handshaken.clear()
        self._say(status)

    async def _greet(self) -> None:
        """Send `computer.hello` as the first call on this tunnel; retry until DQX takes it
        or the tunnel ends."""
        delay = self._retry[0]
        while True:
            manifest = await self.manifest()
            device = self._device
            assert device is not None
            try:
                await device.call("computer.hello", {"manifest": manifest}, CALL)
            except Offline:
                return
            except (TimeoutError, RemoteError) as error:
                if isinstance(error, RemoteError) and error.code == "INVALID_MANIFEST":
                    # DQX reads manifests differently from this program; keep asking,
                    # since DQX may be upgraded.
                    self._say("refused")
                reason = (
                    f"{error.code}: {error}"
                    if isinstance(error, RemoteError)
                    else "no answer"
                )
                log.warning("DQX did not take this Mac's hello: %s", reason)
                await self._clock.sleep(delay)
                delay = min(delay * 2, self._retry[1])
                continue
            self._greeted.set()
            self._say("online")
            return

    async def _revoke(self) -> bool:
        assert self._device is not None
        try:
            await self._device.call("computer.revoke", {}, CALL)
        except (Offline, TimeoutError, RemoteError) as error:
            log.warning("DQX did not take the revocation: %s", error)
            return False
        return True

    def _hint(self, method: str, params: Params) -> None:
        """Tell DQX something it may also learn by asking again, so losing it is fine."""
        if not self._greeted.is_set():
            return
        task = asyncio.create_task(self._send_hint(method, params))
        self._hints.add(task)
        task.add_done_callback(self._hints.discard)

    async def _send_hint(self, method: str, params: Params) -> None:
        device = self._device
        assert device is not None
        try:
            await device.call(method, params, CALL)
        except (Offline, TimeoutError, RemoteError) as error:
            log.info("DQX missed %s: %s", method, error)

    def _say(self, status: str) -> None:
        if status != self._status:
            self._status = status
            self._report(status)

    async def _stop(self) -> None:
        """Stop everything this program started. Work stopped this way stays `running` in
        the log, so the next start marks it lost."""
        tasks = [*self._tasks.values(), *self._hints]
        if self._greeting is not None:
            tasks.append(self._greeting)
        await _end(*tasks)

    # Work

    async def _serve(self, peer: str, method: str, params: Params) -> Params:
        if method == "work.start":
            return await self._start(params)
        if method == "work.get":
            return _answer(await self._work_log.get(_work_id(params)))
        if method == "work.cancel":
            return await self._cancel_work(
                _work_id(params), codex=params.get("kind") == "codex"
            )
        raise RemoteError("UNKNOWN_METHOD", f"This Mac does not answer {method}")

    @property
    def _work_log(self) -> Log:
        assert self._log is not None
        return self._log

    async def _start(self, params: Params) -> Params:
        id, kind, body, wait = _start_params(params)
        plans = {"tool": self._tool, "codex": self._codex_step}
        if kind not in plans:
            raise RemoteError("INVALID_PARAMS", f"This Mac does no {kind} work")
        plan = plans[kind](body)
        digest = _digest(kind, body)

        async def accept() -> None:
            work, created = await self._work_log.add(id, kind, digest, plan.what)
            if work.kind == "cancel":
                return
            if work.digest != digest:
                raise RemoteError(
                    "CONFLICT", f"{id} was asked before with other params"
                )
            if not created:
                if work.state != "lost" or not plan.again:
                    return
                await self._work_log.move(id, "running")
            crashpoint("work.recorded")
            self._spawn(id, plan.run)

        # Closing the tunnel cancels its RPC handlers, but not SQLite's writer.
        # Finish registering the task before a stop or another start can see it.
        async with self._lock:
            pending = asyncio.create_task(accept())
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                raise
        return await self._hold(id, wait)

    def _tool(self, body: Params) -> _Plan:
        name, arguments = body.get("name"), body.get("arguments")
        if (
            set(body) != {"name", "arguments"}
            or not isinstance(name, str)
            or name not in self._tools
            or not isinstance(arguments, dict)
        ):
            raise RemoteError("INVALID_PARAMS", "This Mac runs only its own tools")
        tool = self._tools[name]
        return _Plan(
            f"工具 {name}",
            lambda: tool.run(arguments),
            tool.definition["replay"] == "safe",
        )

    def _codex_step(self, body: Params) -> _Plan:
        codex = self._codex
        if codex is None or self._setup.command is None:
            raise RemoteError("UNAVAILABLE", self._setup.runner()["hint"])
        try:
            step = check_step(body)
        except InvalidStep as error:
            raise RemoteError("INVALID_PARAMS", str(error)) from None
        # Codex may have run commands and changed files before it ended, so a lost
        # step never runs again; DQX tells the owner instead (COMPUTERS.md §3.3).
        return _Plan(f"Codex 的一步（{step['bot']}）", lambda: codex.step(step), False)

    async def _hold(self, id: str, wait: float) -> Params:
        """The work's state once it ends or `wait` seconds pass."""
        ended = self._ended.get(id)
        if ended is not None:
            with suppress(TimeoutError):
                await within(self._clock, wait, ended.wait())
        return _answer(await self._work_log.get(id))

    async def _cancel_work(self, id: str, *, codex: bool) -> Params:
        async with self._lock:
            if codex:
                await self._work_log.stop_if_missing(id)
            task = self._tasks.get(id)
            if task is not None and id not in self._stopping:
                self._stopping.add(id)
                task.cancel()
        if task is not None:
            await asyncio.wait({task})
            # Set when the work had already finished before the cancellation landed.
            self._stopping.discard(id)
        work = await self._work_log.get(id)
        if (
            work is not None
            and work.kind in {"codex", "cancel"}
            and self._codex is not None
        ):
            await self._codex.cancel(id.rpartition(":")[0])
        return _answer(work)

    def _spawn(self, id: str, run: Callable[[], Awaitable[Params]]) -> None:
        # The work runs in a task of its own: the call that started it ends when the
        # tunnel drops, and the work must not end with it.
        ended = asyncio.Event()
        task = asyncio.create_task(self._perform(id, run, ended))
        self._tasks[id] = task
        self._ended[id] = ended

        def finished(_: asyncio.Task[None]) -> None:
            if self._tasks.get(id) is task:
                del self._tasks[id], self._ended[id]

        task.add_done_callback(finished)

    async def _perform(
        self, id: str, run: Callable[[], Awaitable[Params]], ended: asyncio.Event
    ) -> None:
        work_log = self._work_log
        try:
            try:
                result = await run()
            except asyncio.CancelledError:
                if id not in self._stopping:
                    raise
                # DQX cancelled it: the cancellation ends here, recorded as stopped.
                self._stopping.discard(id)
                current = asyncio.current_task()
                assert current is not None
                current.uncancel()
                await work_log.move(id, "stopped")
                return
            except Interrupted as error:
                log.warning("Work %s was cut off: %s", id, error)
                await work_log.move(id, "lost")
            except Exception:
                # A bug, not an answer: the work ended in an unknown place, which is
                # what lost means. DQX hears of it and stops waiting.
                log.exception("Work %s failed on this Mac", id)
                await work_log.move(id, "lost")
            else:
                crashpoint("work.finished")
                await work_log.move(id, "done", result)
            self._hint("work.done", {"id": id})
        finally:
            ended.set()


async def _refuse(peer: str, method: str, params: Params) -> Params:
    raise RemoteError("NOT_SERVING", "This Mac is pairing or forgetting, not working")


async def _end(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)


def _work_id(params: Params) -> str:
    id = params.get("id")
    if not isinstance(id, str) or not 0 < len(id) <= 200:
        raise RemoteError("INVALID_PARAMS", "A work needs an id")
    return id


def _start_params(params: Params) -> tuple[str, str, Params, float]:
    id, kind, body = _work_id(params), params.get("kind"), params.get("params")
    wait = params.get("wait", 0)
    if (
        not isinstance(kind, str)
        or not isinstance(body, dict)
        or type(wait) not in (int, float)
        or not 0 <= wait <= MAX_WAIT
    ):
        raise RemoteError("INVALID_PARAMS", "work.start needs kind, params and wait≤60")
    return id, kind, body, float(wait)


def _digest(kind: str, params: Params) -> str:
    """Equal for the same kind and params, however DQX orders the keys."""
    text = json.dumps(
        [kind, params], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _answer(work: Work | None) -> Params:
    if work is None:
        return {"state": "missing"}
    if work.result is None:
        return {"state": work.state}
    return {"state": work.state, "result": work.result}


def _write_private(path: Path, data: dict[str, str]) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.unlink(missing_ok=True)
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file)
    os.replace(temp, path)
