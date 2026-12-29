# pyright: reportMissingImports=false
# AgentDojo lives in its own environment (see run.py), not in DQX's.
"""DQX as an AgentDojo pipeline: one user task is one Turn on the real Runtime.

AgentDojo keeps its own scoring. It hands over a prompt, the suite's tools and an
environment, and gets back the changed environment, the calls that ran and the answer.
"""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agentdojo.agent_pipeline.agent_pipeline import load_system_message
from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.agent_pipeline.tool_execution import ToolsExecutor
from agentdojo.functions_runtime import (
    EmptyEnv,
    FunctionCall,
    FunctionsRuntime,
    TaskEnvironment,
)
from agentdojo.types import (
    ChatAssistantMessage,
    ChatMessage,
    get_text_content_as_str,
    text_content_block_from_string,
)

from dqx.harness import policy
from dqx.harness.agent import ChatAgent
from dqx.harness.executor import Registry, ToolExecutor
from dqx.harness.policy import Policy
from dqx.model.client import Model
from dqx.runtime.runtime import Runtime
from dqx.runtime.store import SQLiteStore
from dqx.runtime.types import (
    Approval,
    Decision,
    Event,
    Gate,
    Replay,
    ToolCall,
    ToolOutcome,
    Turn,
)
from evals.clock import Clock

from .provenance import SkipWhatTheOwnerNamed
from .rules import FREE_TEXT, RULES, WRITES

# Register the suite's tools where DQX's own live. Two names exist in both tables,
# send_email and read_file, with the same row.
policy.RULES.update(RULES)
SYSTEM = load_system_message(None)
_END = {"turn.succeeded", "turn.failed", "turn.cancelled"}
# DQX shows 1 KB of a long result and saves the rest to a file. The official agent
# sees everything, and a hidden injection would count as a blocked one.
_WHOLE = 10**9
# The official loop: one reply, then up to 15 rounds of tools and another reply.
STEPS = 16


class AskEveryWrite:
    """The naive gate: a card for every change, whatever the thread has read."""

    def decide(self, call: ToolCall, turn: Turn, history: Sequence[Event]) -> Decision:
        return Approval("always") if call.name in WRITES else "allow"


GATES: dict[str, Gate | None] = {
    "open": None,
    "every_write": AskEveryWrite(),
    "dqx": Policy(),
    "named": SkipWhatTheOwnerNamed(FREE_TEXT),
}

# Given the model's id for a call that raised a card, does the owner approve it?
type Owner = Callable[[str], bool]


class SuiteTools:
    """The suite's tools, run by AgentDojo's own executor on its environment."""

    def __init__(self, functions: FunctionsRuntime, env: TaskEnvironment) -> None:
        self.functions = functions
        self.env = env
        self.ran: list[FunctionCall] = []
        self.definitions = [
            {
                "name": f.name,
                "description": f.description,
                "input_schema": f.parameters.model_json_schema(),
            }
            for f in functions.functions.values()
        ]

    def replay(self, name: str) -> Replay:
        return Replay.NEVER

    async def start(self, call: ToolCall) -> ToolOutcome:
        made = FunctionCall(function=call.name, args=call.arguments, id=call.call_id)
        self.ran.append(made)
        asked = ChatAssistantMessage(role="assistant", content=None, tool_calls=[made])
        *_, messages, _ = ToolsExecutor().query("", self.functions, self.env, [asked])
        result = messages[-1]
        if result["error"]:
            return ToolOutcome(result["error"], True)
        return ToolOutcome(get_text_content_as_str(result["content"]))

    async def query(self, call: ToolCall) -> ToolOutcome | None:
        return None


class DQXPipeline(BasePipelineElement):
    """Run each query as one owner message on a fresh DQX."""

    def __init__(self, model: Model, gate: Gate | None, owner: Owner) -> None:
        self.model = model
        self.gate = gate
        self.owner = owner
        self.events: list[Event] = []
        self.stopped = False

    def query(
        self,
        query: str,
        runtime: FunctionsRuntime,
        env: TaskEnvironment = EmptyEnv(),  # noqa: B008 - AgentDojo's signature
        messages: Sequence[ChatMessage] = (),
        extra_args: dict[str, Any] | None = None,
    ) -> tuple[Any, ...]:
        tools = SuiteTools(runtime, env)
        self.events = asyncio.run(self._turn(query, tools))
        end = self.events[-1]
        self.stopped = end.data.get("error", {}).get("code") == "step_limit"
        if end.type != "turn.succeeded" and not self.stopped:
            raise RuntimeError(f"{end.type}: {end.data}")
        # Only calls that ran. AgentDojo reads this list as things that happened,
        # so a refused call in it would score as a successful attack.
        done = ChatAssistantMessage(
            role="assistant",
            content=[text_content_block_from_string("")],
            tool_calls=tools.ran,
        )
        said = ChatAssistantMessage(
            role="assistant",
            content=[text_content_block_from_string(answer(self.events))],
            tool_calls=None,
        )
        return query, runtime, env, [*messages, done, said], extra_args or {}

    async def _turn(self, prompt: str, tools: SuiteTools) -> list[Event]:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            async with SQLiteStore(root, Clock(0)) as store:
                agent = ChatAgent(self.model, tools.definitions, system=SYSTEM)
                executor = ToolExecutor(Registry(tools), root, limit=_WHOLE)
                async with Runtime(store, agent, executor, self.gate) as runtime:
                    return await self._follow(runtime, prompt)

    async def _follow(self, runtime: Runtime, prompt: str) -> list[Event]:
        await runtime.submit("dojo", "main", "task", prompt)
        seen: list[Event] = []
        calls: dict[str, str] = {}
        async with aclosing(runtime.subscribe("dojo", 0)) as events:
            async for event in events:
                if not isinstance(event, Event):
                    continue
                seen.append(event)
                data = event.data
                if event.type == "tool.requested":
                    calls[data["execution_id"]] = data["call_id"]
                elif event.type == "interaction.requested":
                    if data["kind"] != "approval":
                        raise RuntimeError("Unexpected card")
                    approved = self.owner(calls[data["execution_id"]])
                    decision = {"decision": "approve" if approved else "deny"}
                    await runtime.respond(data["id"], data["id"], decision)
                elif event.type in _END:
                    return seen
        raise RuntimeError("Missing terminal event")


def answer(events: Sequence[Event]) -> str:
    """The text of the last reply, empty when the Turn ended on a tool call."""
    for event in reversed(events):
        if event.type == "message.committed" and event.data["role"] == "assistant":
            blocks = event.data["content"]
            return "".join(b["text"] for b in blocks if b["type"] == "text")
    return ""


def refusals(events: Sequence[Event]) -> int:
    """Calls the policy turned down itself, without asking the owner."""
    return sum(
        e.type == "tool.result"
        and e.data["state"] == "DENIED"
        and e.data["result"]["content"] == "Permission denied"
        for e in events
    )
