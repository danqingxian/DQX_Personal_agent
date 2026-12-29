"""Named project storage and dispatch. File work runs in a disposable container."""

import asyncio
import json
import os
import re
import secrets
import sys
from pathlib import Path

from computer import containers, workloads
from computer.network import registry
from computer.protocol import PROJECT_ACTIONS, SLUG, Data

DISK = Path("/var/lib/dqxprojects")


def folders() -> list[str]:
    if not DISK.is_mount():
        raise OSError("Project disk is not mounted")
    return sorted(
        p.name
        for p in DISK.iterdir()
        if re.fullmatch(SLUG, p.name) and p.is_dir() and not p.is_symlink()
    )


def create(key: str) -> None:
    if not re.fullmatch(SLUG, key) or not DISK.is_mount():
        raise ValueError
    target = DISK / key
    target.mkdir(mode=0o700)
    os.chown(target, 1000, 1000)


def mount(key: str) -> list[str]:
    if not re.fullmatch(SLUG, key):
        raise ValueError
    return ["--mount", f"type=bind,src={DISK / key},dst=/work"]


# Installers run without access to project files. Only their package archive
# crosses into a worker with a project mount.
ARCHIVE_LIMIT = 24 * 1024 * 1024
SPECS = {
    "npm": r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*@\d+\.\d+\.\d+",
    "pip": r"[A-Za-z0-9][A-Za-z0-9._-]*==\d+(?:\.\d+){1,3}",
}


def valid_project_action(args: Data) -> bool:
    kind = args.get("action")
    if kind not in PROJECT_ACTIONS or not all(
        isinstance(v, str) for v in args.values()
    ):
        return False
    if kind == "install":
        pattern = SPECS.get(args.get("manager", ""))
        packages = args.get("packages", "").split()
        return bool(
            pattern
            and 1 <= len(packages) <= 12
            and all(len(p) < 128 and re.fullmatch(pattern, p) for p in packages)
        )
    if kind in ("run", "serve"):
        return bool(args.get("command"))
    if kind in ("write", "preview"):
        return bool(args.get("path")) and (kind == "preview" or "text" in args)
    return True


async def worker(name: str, mounts: list[str], data: bytes) -> tuple[Data, bytes]:
    image = await containers.image()
    script = await asyncio.to_thread(
        Path(__file__).with_name("project_worker.py").read_text
    )
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/docker",
        "run",
        "-i",
        "--rm",
        "--pull=never",
        *containers.sandbox(),
        "--name",
        name,
        "--label",
        # Share the startup sweep with the other disposable desktops.
        "dqx-next-desk=true",
        "--log-driver=none",
        "--user=1000:1000",
        "--workdir=/work",
        *mounts,
        "--entrypoint=/usr/bin/python3",
        image,
        "-I",
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4 * 1024 * 1024,
    )
    assert process.stdin and process.stdout
    try:
        async with asyncio.timeout(48):
            process.stdin.write(data)
            process.stdin.close()
            result = json.loads(await process.stdout.readline())
            try:
                await process.stdout.readexactly(ARCHIVE_LIMIT + 1)
                raise ValueError
            except asyncio.IncompleteReadError as eof:
                archive = eof.partial
            if (
                await process.wait()
                or not isinstance(result, dict)
                or not isinstance(result.get("ok"), bool)
                or not isinstance(result.get("output"), str)
            ):
                raise ValueError
            return result, archive
    finally:
        if process.returncode is None:
            await containers.cleanup("rm", "-f", name)
            # Drain any remaining bounded pipe buffers before waiting for exit.
            await process.communicate()


async def in_project(key: str, action: Data, archives: list[bytes]) -> Data:
    header = json.dumps(
        {"action": action, "archives": list(map(len, archives))}, ensure_ascii=False
    )
    result, _ = await worker(
        "dqx-files-" + secrets.token_hex(8),
        mount(key),
        header.encode() + b"\n" + b"".join(archives),
    )
    return result


async def install(key: str, args: Data) -> Data:
    name = "dqx-installer-" + secrets.token_hex(8)
    sock = containers.ROOT / (name + ".sock")
    try:
        async with await asyncio.start_unix_server(registry, sock):
            os.chown(sock, 1000, 1000)
            mounts = [
                "--tmpfs",
                "/work:exec,size=128m,mode=1777",
                "--mount",
                f"type=bind,src={sock},dst=/packages.sock,readonly",
            ]
            result, archive = await worker(
                name,
                mounts,
                json.dumps({"action": args, "archives": []}).encode() + b"\n",
            )
    finally:
        await asyncio.to_thread(sock.unlink, missing_ok=True)
    if result["ok"]:
        installed = await in_project(
            key, {"action": "replace", "manager": args["manager"]}, [archive]
        )
        if not installed["ok"]:
            return installed
    return result


async def execute(key: str, args: Data) -> Data:
    if (
        not isinstance(key, str)
        or not re.fullmatch(SLUG, key)
        or not isinstance(args, dict)
        or not valid_project_action(args)
    ):
        return {
            "ok": False,
            "output": "Invalid project action. Use a lowercase slug, relative paths and exact package versions.",
        }
    try:
        kind = args["action"]
        keys = await asyncio.to_thread(folders)
        if kind == "projects":
            return await workloads.listing(keys)
        if kind == "create":
            if key in keys:
                return {
                    "ok": False,
                    "output": "Project already exists. Use it directly.",
                }
            await asyncio.to_thread(create, key)
            return {"ok": True, "output": "Created persistent project " + key}
        if key not in keys:
            return {
                "ok": False,
                "output": "Unknown project. List projects or create a named one first.",
            }
        if kind == "install":
            return await install(key, args)
        if kind in ("write", "preview"):
            return await in_project(key, args, [])
        return await workloads.execute(key, args, mount(key))
    except (OSError, ValueError, RuntimeError) as exc:
        print("Project unavailable", type(exc).__name__, file=sys.stderr, flush=True)
        return {
            "ok": False,
            "output": "Project operation failed. Inspect files, job or status before retrying.",
        }
