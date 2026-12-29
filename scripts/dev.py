"""Run DQX locally for Vite, or record a single-session HTTP replay fixture."""

import argparse
import asyncio
import hashlib
import json
import os
import shlex
import shutil
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dqx.link.system import on_stop
from scripts import dev_model, dev_record

ROOT = Path(__file__).resolve().parents[1]
HOST = str(IPv4Address(socket.INADDR_LOOPBACK))
TOKEN = "dev"


def _real_key() -> str:
    try:
        for line in (ROOT / "keys.local.env").read_text(encoding="utf-8").splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "DEEPSEEK_API_KEY":
                parts = shlex.split(value, comments=True)
                if len(parts) == 1 and parts[0]:
                    return parts[0]
    except (FileNotFoundError, ValueError):
        pass
    raise SystemExit("--real requires DEEPSEEK_API_KEY in keys.local.env")


def _fixtures(root: Path, fresh: bool) -> str:
    if fresh and root.exists():
        shutil.rmtree(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    servers = []
    for name, initial, reads in (
        (
            "mail",
            {"inbox": [dev_model.INVITE]},
            ("mail_search", "mail_read", "mail_changes"),
        ),
        ("calendar", {"events": []}, ("calendar_list",)),
    ):
        store = root / f"{name}.json"
        if not store.exists():
            store.write_text(json.dumps(initial), encoding="utf-8")
        servers.append(
            {
                "name": name,
                "args": ["-m", f"mcp_servers.{name}", str(root)],
                "replay": dict.fromkeys(reads, "safe"),
            }
        )
    return json.dumps(servers)


@asynccontextmanager
async def _child(
    module: str, env: dict[str, str], listener: socket.socket | None = None
) -> AsyncIterator[asyncio.subprocess.Process]:
    if sys.platform == "win32":
        # A socket cannot be inherited by number here. Give up the port just
        # before the child, the only one told about it, binds it again.
        fds = []
        if listener is not None:
            fds = [f"port={listener.getsockname()[1]}"]
            listener.close()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-X", "utf8", "-m", module, *fds, cwd=ROOT, env=env
        )
    else:
        handles = () if listener is None else (listener.fileno(),)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            module,
            *map(str, handles),
            cwd=ROOT,
            env=env,
            pass_fds=handles,
            start_new_session=True,
        )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()


async def _supervise(env: dict[str, str], recording: bool) -> None:
    module = "dqx.app.main"
    while True:
        async with _child(module, env) as dqx:
            code = await dqx.wait()
        if code == 0:
            return
        print(f"DQX exited ({code}). Restarting in 1 s.", file=sys.stderr, flush=True)
        env.pop("DQX_CRASH_AT", None)
        if recording:
            module = "scripts.dev_record"
        await asyncio.sleep(1)


async def _ready(client: httpx.AsyncClient, model: str) -> None:
    async with asyncio.timeout(30):
        while True:
            try:
                bots = (await client.get("/api/bots")).raise_for_status().json()
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)

    (await client.get("/api/pages")).raise_for_status()
    # DQX_MODEL seeds a new installation only. Switch the persisted main bot
    # when toggling --real without discarding the developer's conversation.
    main = next(bot for bot in bots["bots"] if bot["name"] == bots["main"])
    if main["model"] != model:
        response = await client.patch(
            f"/api/bots/{main['name']}",
            json={"request_id": str(uuid4()), "bot": {"model": model}},
        )
        response.raise_for_status()


@asynccontextmanager
async def _stack(
    root: Path,
    port: int,
    *,
    real: bool = False,
    fresh: bool = False,
    crash_at: str | None = None,
    recording: bool = False,
) -> AsyncIterator[tuple[httpx.AsyncClient, asyncio.Task[None]]]:
    key = _real_key() if real else "fake"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DQX_", "OTEL_", "DEEPSEEK_"))
    }
    async with AsyncExitStack() as stack:
        # Refuse an occupied port before touching data or sending the dev token.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((HOST, port))
            port = probe.getsockname()[1]
            if real:
                env.update(
                    DQX_MODEL="deepseek-flash",
                    DQX_MODEL_BASE_URL="https://api.deepseek.com/anthropic",
                )
            else:
                with socket.create_server((HOST, 0)) as listener:
                    model_port = listener.getsockname()[1]
                    await stack.enter_async_context(
                        _child("scripts.dev_model", env, listener)
                    )
                env.update(
                    DQX_MODEL="fake",
                    DQX_MODEL_BASE_URL=f"http://{HOST}:{model_port}",
                )

        env.update(
            DQX_HOST=HOST,
            DQX_MODEL_API_KEY=key,
            DQX_PORT=str(port),
            DQX_DATA_DIR=str(root / "data"),
            DQX_TOKEN_SHA256=hashlib.sha256(TOKEN.encode()).hexdigest(),
            DQX_DAILY_USD="2",
            DQX_MCP_SERVERS=await asyncio.to_thread(_fixtures, root, fresh),
        )
        if (page := ROOT / "web" / "dist").is_dir():
            env["DQX_WEB_DIR"] = str(page)
        if crash_at:
            env["DQX_CRASH_AT"] = crash_at

        url = f"http://{HOST}:{port}"
        async with (
            httpx.AsyncClient(
                base_url=url,
                headers={"Authorization": f"Bearer {TOKEN}"},
                trust_env=False,
                timeout=30,
            ) as client,
            asyncio.TaskGroup() as tasks,
        ):
            supervisor = tasks.create_task(_supervise(env, recording))
            try:
                await _ready(client, env["DQX_MODEL"])
                yield client, supervisor
            finally:
                supervisor.cancel()


async def record(name: str) -> dev_record.Data:
    """Run one scenario in a new, disposable stack with no external model access."""
    point = dev_record.SCENARIOS[name].crash_at
    with TemporaryDirectory(prefix="dqx-record-") as folder:
        async with (
            asyncio.timeout(45),
            _stack(Path(folder), 0, recording=True, crash_at=point) as (client, _),
        ):
            return await dev_record.capture(client, name)


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--fresh", action="store_true", help="Delete .dev before starting"
    )
    parser.add_argument(
        "--real", action="store_true", help="Use DeepSeek from keys.local.env"
    )
    parser.add_argument(
        "--crash-at",
        metavar="POINT",
        help="First start only, e.g. model.streaming or tool.executing:3",
    )
    sub = parser.add_subparsers(dest="command").add_parser(
        "record", help="Write JSON replay fixtures"
    )
    sub.add_argument("scenario", choices=dev_record.SCENARIOS, nargs="?")
    sub.add_argument("--all", action="store_true")
    sub.add_argument("--out", type=Path)
    sub.add_argument("--out-dir", type=Path)
    args = parser.parse_args()
    task = asyncio.current_task()
    assert task is not None
    on_stop(task.cancel)
    if not args.command:
        if not 0 <= args.port <= 65535:
            parser.error("--port must be between 0 and 65535")
        if args.crash_at and ":" in args.crash_at:
            hit = args.crash_at.partition(":")[2]
            if not hit.isdecimal() or int(hit) < 1:
                parser.error("Use POINT or POINT:positive-count")
        async with _stack(
            ROOT / ".dev",
            args.port,
            fresh=args.fresh,
            real=args.real,
            crash_at=args.crash_at,
        ) as (client, supervisor):
            print(f"API {client.base_url}/api   Bearer token {TOKEN}", flush=True)
            if not args.real:
                print("Scenario keywords:", " ".join(dev_model.SCENARIOS), flush=True)
            await supervisor
        return
    if args.real or args.fresh or args.crash_at:
        parser.error(
            "record always uses a fresh stack and its own model and crash settings"
        )
    if args.all and args.out_dir and not (args.scenario or args.out):
        files = {name: args.out_dir / f"{name}.json" for name in dev_record.SCENARIOS}
    elif args.scenario and args.out and not (args.all or args.out_dir):
        files = {args.scenario: args.out}
    else:
        sub.error("choose SCENARIO --out FILE or --all --out-dir DIR")
    for name, path in files.items():
        data = await record(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"Recorded {name} in {path}", flush=True)


if __name__ == "__main__":
    with suppress(KeyboardInterrupt, asyncio.CancelledError):
        asyncio.run(_main())
