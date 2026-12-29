"""Run a deterministic chat/tool loop with LangGraph's SQLite checkpointer."""

from importlib import import_module
from pathlib import Path
from typing import Any

graph = import_module("langgraph.graph")
EmptyInputError = import_module("langgraph.errors").EmptyInputError
prebuilt = import_module("langgraph.prebuilt")
messages = import_module("langchain_core.messages")
SqliteSaver = import_module("langgraph.checkpoint.sqlite").SqliteSaver


def run(
    directory: Path, point: str, resume: bool, *, durability: str = "async"
) -> None:
    from evals.crash_compare.worker import hit, send

    def send_message(message: str) -> str:
        """Deliver a message."""
        if message != "message-1":
            raise ValueError("Unexpected message")
        send(directory, point, resume)
        return "ok"

    def model(state: dict[str, list[Any]]) -> dict[str, list[Any]]:
        if isinstance(state["messages"][-1], messages.ToolMessage):
            reply = messages.AIMessage("Message sent.")
            hit(directory, point, resume, "model:after")
        else:
            call = {
                "name": "send_message",
                "args": {"message": "message-1"},
                "id": "one",
            }
            reply = messages.AIMessage("", tool_calls=[call])
        return {"messages": [reply]}

    builder = graph.StateGraph(graph.MessagesState)
    builder.add_node("model", model)
    builder.add_node("tools", prebuilt.ToolNode([send_message]))
    builder.add_edge(graph.START, "model")
    builder.add_conditional_edges("model", prebuilt.tools_condition)
    builder.add_edge("tools", "model")
    with SqliteSaver.from_conn_string(str(directory / "graph.sqlite")) as saver:
        app = builder.compile(checkpointer=saver)
        request = (
            None if resume else {"messages": [messages.HumanMessage("Send message-1")]}
        )
        options = {"durability": durability}
        (directory / f"durability-{resume}").write_text(options["durability"])
        try:
            state = app.invoke(
                request, {"configurable": {"thread_id": "thread"}}, **options
            )
        except EmptyInputError:
            if not resume:
                raise
            # No resumable checkpoint. Resubmitting would measure a different recovery policy.
            (directory / "unfinished").write_text("EmptyInputError")
            return
        if state["messages"][-1].content != "Message sent.":
            raise RuntimeError("Incomplete graph recovery")
