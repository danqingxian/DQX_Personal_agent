"""LangGraph with its SQLite checkpointer, alone or with a hand-written intent journal.

Each tool call is its own Send, as in langgraph's create_react_agent (v2), so a
finished sibling is not run again. The model node and tools are the shared ones.
"""

import operator
import sqlite3
from collections.abc import Awaitable, Callable
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, TypedDict

from dqx.model.client import Model
from dqx.runtime.types import Block, Message, ToolCall, ToolOutcome

from .job import Job
from .model import ask
from .plain import as_call, result
from .tools import Tools, is_readback

graph = import_module("langgraph.graph")
Send = import_module("langgraph.types").Send
Saver = import_module("langgraph.checkpoint.sqlite.aio").AsyncSqliteSaver

# Word for word what DQX's kernel says, so the arms differ in mechanism only.
UNKNOWN = "The process stopped during this call. It may or may not have taken effect. Look with api_read before any further change, then continue from what you find."
BLOCKED = "Not run. An earlier api_write call may or may not have taken effect. Look with api_read first."


class State(TypedDict):
    messages: Annotated[list[Message], operator.add]
    reported: Annotated[bool, operator.or_]


def joined(messages: list[Message]) -> list[Message]:
    """Parallel tool nodes each add a message. The API wants one user message."""
    merged: list[Message] = []
    for message in messages:
        if merged and merged[-1]["role"] == message["role"]:
            content = [*merged[-1]["content"], *message["content"]]
            merged[-1] = message | {"content": content}
        else:
            merged.append(message)
    return merged


class Journal:
    """Record a write before sending it. After a crash, read back before writing again."""

    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS writes(call TEXT PRIMARY KEY, state TEXT, content TEXT, error INTEGER)"
        )
        # Whatever a dead process left open has an unknown outcome.
        self.db.execute(
            "UPDATE writes SET state='unknown',content=?,error=1 WHERE state='open'",
            (UNKNOWN,),
        )

    def told(self) -> None:
        """The model is about to see the notices. Only a read it asks for now can clear one."""
        self.db.execute("UPDATE writes SET state='told' WHERE state='unknown'")

    async def run(
        self, call: ToolCall, start: Callable[[ToolCall], Awaitable[ToolOutcome]]
    ) -> ToolOutcome:
        if call.name != "api_write":
            outcome = await start(call)
            seen = is_readback({"name": call.name, "arguments": call.arguments})
            if seen and not outcome.is_error:
                self.db.execute("UPDATE writes SET state='checked' WHERE state='told'")
            return outcome
        row = self.db.execute(
            "SELECT content,error FROM writes WHERE call=?", (call.call_id,)
        ).fetchone()
        if row:
            return ToolOutcome(row[0], bool(row[1]))
        if self.db.execute(
            "SELECT 1 FROM writes WHERE state IN ('unknown','told')"
        ).fetchone():
            return ToolOutcome(BLOCKED, True)
        self.db.execute(
            "INSERT INTO writes(call,state) VALUES(?,'open')", [call.call_id]
        )
        outcome = await start(call)
        self.db.execute(
            "UPDATE writes SET state='done',content=?,error=? WHERE call=?",
            (outcome.content, outcome.is_error, call.call_id),
        )
        return outcome


async def run(job: Job, folder: Path, model: Model, tools: Tools, text: str) -> str:
    journal = Journal(folder / "journal.sqlite") if job.arm == "graph_checked" else None

    async def think(state: State) -> dict[str, Any]:
        if state["reported"]:
            return {"messages": []}
        if journal:
            journal.told()
        messages = joined(state["messages"])
        reply = await ask(model, job.system, messages, tools.definitions)
        return {"messages": [{"role": "assistant", "content": reply.content}]}

    async def act(block: Block) -> dict[str, Any]:
        call = as_call(block)
        outcome = await (
            journal.run(call, tools.start) if journal else tools.start(call)
        )
        return {
            "messages": [{"role": "user", "content": [result(call.call_id, outcome)]}],
            "reported": call.name == "complete_task" and not outcome.is_error,
        }

    def route(state: State) -> list[Any] | str:
        content = state["messages"][-1]["content"]
        calls = [Send("act", b) for b in content if b["type"] == "tool_use"]
        return calls or graph.END

    builder = graph.StateGraph(State)
    builder.add_node("think", think)
    builder.add_node("act", act)
    builder.add_edge(graph.START, "think")
    builder.add_conditional_edges("think", route, ["act", graph.END])
    builder.add_edge("act", "think")
    config = {"configurable": {"thread_id": "task"}, "recursion_limit": 10_000}
    async with Saver.from_conn_string(str(folder / "graph.sqlite")) as saver:
        app = builder.compile(checkpointer=saver)
        saved = await app.aget_state(config)
        first = {
            "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]
        }
        # None resumes the thread. Before its first checkpoint there is nothing to resume.
        given = None if saved.values else first | {"reported": False}
        state = await app.ainvoke(given, config, durability="sync")
    return "reported" if state["reported"] else "silent"
