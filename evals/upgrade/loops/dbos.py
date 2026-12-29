"""The loop on DBOS. The workflow is replayed, and finished steps return their record."""

from importlib import import_module
from typing import Any

from evals.upgrade.world import here, protected, use

DBOS = import_module("dbos").DBOS
world = here()
TOOL = world.write_v1


@DBOS.step()
async def model(task: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    return await world.model(task, results, TOOL)


@DBOS.step()
async def check(arguments: dict[str, Any]) -> None:
    await world.step("check", arguments)


@DBOS.step()
async def announce(arguments: dict[str, Any]) -> None:
    await world.step("announce", arguments)


@DBOS.step()
async def write(arguments: dict[str, Any]) -> dict[str, Any]:
    return await use(TOOL, arguments)


@DBOS.workflow()
async def turn(task: str) -> str:
    results: list[dict[str, Any]] = []
    while True:
        reply = await model(task, results)
        if not reply["call"]:
            return reply["text"]
        arguments = reply["call"]["arguments"]
        await check(arguments)
        await announce(arguments)
        if protected(arguments):
            await approval(arguments, reply["call"]["id"])
        results.append(await write(arguments))
        if pause := results[-1].get("again_in"):
            world.caught(task, "timer", len(results))
            await DBOS.sleep_async(pause)


async def approval(arguments: dict[str, Any], call: str) -> None:
    await DBOS.set_event_async("approval", call)
    world.ask(arguments, call)
    await DBOS.recv_async(call, timeout_seconds=86400)
