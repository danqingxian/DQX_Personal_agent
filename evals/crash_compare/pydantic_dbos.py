"""Recover a Pydantic AI turn via DBOS's startup recovery on local SQLite."""

import asyncio
from importlib import import_module
from pathlib import Path
from typing import Any

dbos = import_module("dbos")
ai = import_module("pydantic_ai")
FunctionModel = import_module("pydantic_ai.models.function").FunctionModel
DBOSDurability = import_module("pydantic_ai.durable_exec.dbos").DBOSDurability


def run(directory: Path, point: str, resume: bool) -> None:
    from evals.crash_compare.worker import hit, send

    dbos.DBOS(
        config={
            "name": "mail-recovery",
            "system_database_url": f"sqlite:///{directory / 'dbos.sqlite'}",
            "enable_otlp": False,
            "notification_listener_polling_interval_sec": 0.05,
            "log_level": "ERROR",
        }
    )

    async def model(messages: list[Any], info: object) -> object:
        if any(isinstance(part, ai.ToolReturnPart) for part in messages[-1].parts):
            hit(directory, point, resume, "model:after")
            return ai.ModelResponse(parts=[ai.TextPart("Message sent.")])
        return ai.ModelResponse(
            parts=[ai.ToolCallPart("send_email", {}, tool_call_id="mail")]
        )

    agent = ai.Agent(
        FunctionModel(model), name="mailer", capabilities=[DBOSDurability()]
    )

    @agent.tool_plain
    @dbos.DBOS.step()
    async def send_email() -> str:
        send(directory, point, resume)
        return "sent"

    @dbos.DBOS.workflow()
    async def turn() -> str:
        return (await agent.run("Send message-1.")).output

    dbos.DBOS.launch()
    try:
        if resume:
            # launch requeues the pending workflow. Only observe its saved ID.
            handle = dbos.DBOS.retrieve_workflow("mail")
            answer = handle.get_result(polling_interval_sec=0.02)
        else:
            with dbos.SetWorkflowID("mail"):
                answer = asyncio.run(turn())
        assert answer == "Message sent."
    finally:
        dbos.DBOS.destroy()
