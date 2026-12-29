"""Import one archived turn into a new project. Run from the release root."""

import argparse
import asyncio
import re

from computer import containers, projects


async def restore(turn: str, key: str) -> None:
    """One-time operator import of the previous release's archived project."""
    if not re.fullmatch("[a-f0-9]{32}", turn):
        raise ValueError
    files = [
        containers.ROOT / ".projects" / f"{turn}.{ext}.tgz"
        for ext in ("src", "npm", "pip")
    ]
    archives = await asyncio.to_thread(
        lambda: (
            [files[0].read_bytes()] + [p.read_bytes() for p in files[1:] if p.exists()]
        )
    )
    await asyncio.to_thread(projects.create, key)
    result = await projects.in_project(key, {"action": "restore"}, archives)
    if not result["ok"]:
        raise RuntimeError("Import failed. The original archives are unchanged.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("turn")
    parser.add_argument("project")
    args = parser.parse_args()
    asyncio.run(restore(args.turn, args.project))
