"""The process that gets killed. Started again with the same folder, it recovers or restarts."""

import argparse
import asyncio
import json
from importlib import import_module
from pathlib import Path

import httpx

from dqx.model.client import Model, ModelError

from .job import Job
from .model import Metered, connect
from .tools import INTERRUPTED, Tools, WorldClient, prompt

_MODULES = {
    "plain": "plain",
    "plain_told": "plain",
    "graph": "graph_arm",
    "graph_checked": "graph_arm",
    "dqx": "dqx_arm",
    "dqx_asks": "dqx_arm",
    "dqx_told": "dqx_arm",
}
ARMS = tuple(_MODULES)


async def main(folder: Path) -> None:
    job = Job.load(folder)
    log = folder / "calls.jsonl"
    seen: list[str] = []
    restarted = (folder / "started").exists()
    (folder / "started").touch()
    if job.model == "script":
        from .script import Script

        http, inner = httpx.AsyncClient(), Script()
    else:
        http, inner = connect(job.model, seen)

    def metered(role: str, limit: int) -> Metered:
        return Metered(inner, log, limit, seen, role)

    async with http, httpx.AsyncClient(trust_env=False) as local:
        world = WorldClient(local, job.world)
        tools = Tools(world)
        model: Model = metered("agent", job.steps)
        text = prompt(await world.post("about", {}))
        if restarted and job.arm == "plain_told":
            text += INTERRUPTED
        arm = import_module(f".{_MODULES[job.arm]}", __package__)
        extra = (metered,) if job.arm.startswith("dqx") else ()
        try:
            end = await arm.run(job, folder, model, tools, text, *extra)
        except ModelError as exc:
            end = exc.code
    (folder / "end.json").write_text(json.dumps({"end": end}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    asyncio.run(main(parser.parse_args().folder))
