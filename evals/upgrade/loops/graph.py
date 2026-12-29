"""The loop on LangGraph. Each step is a node, and state is saved after every node."""

import operator
import time
from importlib import import_module
from typing import Annotated, Any, TypedDict

from evals.upgrade.world import here, protected, use

graph = import_module("langgraph.graph")
interrupt = import_module("langgraph.types").interrupt
START, END = graph.START, graph.END
world = here()
TOOL = world.write_v1


class State(TypedDict):
    task: str
    reply: dict[str, Any]
    results: Annotated[list[dict[str, Any]], operator.add]


async def model(state: State) -> dict[str, Any]:
    return {"reply": await world.model(state["task"], state["results"], TOOL)}


async def check(state: State) -> None:
    await world.step("check", state["reply"]["call"]["arguments"])


async def announce(state: State) -> None:
    await world.step("announce", state["reply"]["call"]["arguments"])


async def approve(state: State) -> None:
    call = state["reply"]["call"]
    world.ask(call["arguments"], call["id"])
    interrupt({"approve": call["id"]})


async def write(state: State) -> dict[str, Any]:
    return {"results": [await use(TOOL, state["reply"]["call"]["arguments"])]}


async def pause(state: State) -> None:
    world.caught(state["task"], "timer", len(state["results"]))
    interrupt({"until": time.time() + state["results"][-1]["again_in"]})


def after_model(state: State) -> str:
    return "check" if state["reply"]["call"] else END


def after_announce(state: State) -> str:
    return "approve" if protected(state["reply"]["call"]["arguments"]) else "write"


def after_write(state: State) -> str:
    return "pause" if "again_in" in state["results"][-1] else "model"


def build() -> Any:  # noqa: ANN401 - LangGraph is not installed in DQX's environment
    builder = graph.StateGraph(State)
    builder.add_node("model", model)
    builder.add_node("check", check)
    builder.add_node("announce", announce)
    builder.add_node("approve", approve)
    builder.add_node("write", write)
    builder.add_node("pause", pause)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", after_model)
    builder.add_edge("check", "announce")
    builder.add_conditional_edges("announce", after_announce)
    builder.add_edge("approve", "write")
    builder.add_conditional_edges("write", after_write)
    builder.add_edge("pause", "model")
    return builder


def start(task: str) -> dict[str, Any]:
    return {"task": task, "results": []}
