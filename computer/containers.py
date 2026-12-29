"""Container lifecycle shared by browser sessions and cloud projects."""

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path("/var/lib/dqx-next-computer")


def sandbox(
    *, network: str = "none", memory: str = "700m", scratch: str = "128m"
) -> tuple[str, ...]:
    return (
        "--init",
        "--network",
        network,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        f"/tmp:size={scratch}",
        "--memory",
        memory,
        "--cpus",
        "1",
        "--pids-limit",
        "180",
    )


async def docker(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if args[0] in {"stop", "rm"} else None,
    )
    out, err = await process.communicate()
    if process.returncode:
        raise RuntimeError(
            err.decode(errors="replace").strip() if err else "Container command failed"
        )
    return out.decode().strip()


async def cleanup(*args: str) -> None:
    try:
        await docker(*args)
    except RuntimeError as exc:
        # Docker's --rm can win the race with either stop or rm.
        if not re.search(
            r"No such container|removal .*already in progress", str(exc), re.IGNORECASE
        ):
            print(exc, file=sys.stderr, flush=True)
            raise


async def image() -> str:
    digest = await docker("inspect", "--format={{.Image}}", "dqx-cloud-screen")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError
    return digest
