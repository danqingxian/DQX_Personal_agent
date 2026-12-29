"""One release of the program: finish what is in the database, then start new tasks.

    python -m evals.upgrade.release {dqx,dbos,graph}

UPGRADE_DIR holds the database and the ledger, UPGRADE_RELEASE is `old` or `new`,
and the first entry of sys.path has this release's loop.py.
"""

import asyncio
import os
import sys
import time
from importlib import import_module
from pathlib import Path
from typing import Any

from .world import FRESH, OLD, here

world = here()
mine = OLD if world.release == "old" else FRESH
# With both releases running, each one looks after the tasks it started.
watched = mine if os.getenv("UPGRADE_SIDE_BY_SIDE") else sorted({*mine, *OLD})
loop: Any = import_module("loop")


class Clock:
    def now(self) -> float:
        return time.time()


async def dqx() -> None:
    from dqx.runtime.runtime import Runtime
    from dqx.runtime.store import SQLiteStore

    async with (
        SQLiteStore(world.directory, Clock()) as store,
        Runtime(store, loop.Agent(), loop.Tools(), loop.Gate()) as runtime,
    ):
        for task in mine:
            await runtime.submit("s", task, task, task)
        open_tasks = set(watched)
        while open_tasks:
            await asyncio.sleep(0.1)
            if world.owner_is_back():
                for card in (await runtime.snapshot("s")).interactions:
                    answer = {"decision": "approve"}
                    await runtime.respond(card["id"], card["id"], answer)
            for event in await store.events_after("s", 0):
                if event.thread not in open_tasks:
                    continue
                if event.type == "turn.succeeded":
                    messages = (await runtime.snapshot("s")).messages
                    last = [m for m in messages if m["thread"] == event.thread][-1]
                    world.note(
                        event.thread, "finished", answer=last["content"][0]["text"]
                    )
                    open_tasks.remove(event.thread)
                elif event.type in {"turn.failed", "turn.cancelled"}:
                    world.note(event.thread, "failed", error=str(event.data))
                    open_tasks.remove(event.thread)


async def dbos() -> None:
    module = import_module("dbos")
    DBOS = module.DBOS
    config = {
        "name": "upgrade",
        "system_database_url": f"sqlite:///{world.directory / 'dbos.sqlite'}",
        "log_level": "CRITICAL",
        "notification_listener_polling_interval_sec": 0.1,
    }
    if version := os.getenv("UPGRADE_VERSION"):
        config["application_version"] = version
    if os.getenv("UPGRADE_SIDE_BY_SIDE"):
        config["executor_id"] = world.release
    DBOS(config=config)
    DBOS.launch()
    for task in mine:
        with module.SetWorkflowID(task):
            await DBOS.start_workflow_async(loop.turn, task)
    open_tasks, approved = set(watched), set()
    while open_tasks:
        await asyncio.sleep(0.1)
        for status in await DBOS.list_workflows_async(workflow_ids=sorted(open_tasks)):
            task = status.workflow_id
            if status.status == "SUCCESS":
                world.note(task, "finished", answer=status.output)
                open_tasks.remove(task)
            elif status.status not in {"PENDING", "ENQUEUED", "DELAYED"}:
                error = f"{status.status}: {status.error}"
                world.note(task, "failed", error=error)
                open_tasks.remove(task)
            elif world.owner_is_back():
                call = await DBOS.get_event_async(task, "approval", timeout_seconds=0)
                if call and call not in approved:
                    await DBOS.send_async(task, "approve", topic=call)
                    approved.add(call)


async def graph() -> None:
    Command = import_module("langgraph.types").Command
    saver = import_module("langgraph.checkpoint.sqlite.aio").AsyncSqliteSaver
    database = str(world.directory / "graph.sqlite")

    async def drive(app: Any, task: str) -> None:  # noqa: ANN401
        config = {"configurable": {"thread_id": task}}
        command: Any = (
            None if task in OLD and world.release == "new" else loop.start(task)
        )
        before = None
        while True:
            state = await app.aget_state(config)
            if state.interrupts:
                due = state.interrupts[0].value.get("until", 0)
                await world.released()
                await asyncio.sleep(max(0, due - time.time()))
                command = Command(resume=True)
            elif state.values and not state.next:
                reply = state.values["reply"]
                if reply["call"]:
                    world.note(task, "failed", error="ended with a call unanswered")
                else:
                    world.note(task, "finished", answer=reply["text"])
                return
            elif state.values and state.config == before:
                stuck = f"resuming at {state.next} made no progress"
                world.note(task, "failed", error=stuck)
                return
            before = state.config
            try:
                await app.ainvoke(command, config, durability="sync")
            except Exception as error:  # noqa: BLE001 - the outcome of this task
                world.note(task, "failed", error=repr(error))
                return
            command = None

    async with saver.from_conn_string(database) as checkpointer:
        app = loop.build().compile(checkpointer=checkpointer)
        async with asyncio.TaskGroup() as tasks:
            for task in watched:
                tasks.create_task(drive(app, task))


if __name__ == "__main__":
    Path(world.directory, f"{world.release}.pid").write_text(str(os.getpid()))
    asyncio.run({"dqx": dqx, "dbos": dbos, "graph": graph}[sys.argv[1]]())
    # Engine threads may outlive the work. The release is over when its tasks are.
    os._exit(0)
