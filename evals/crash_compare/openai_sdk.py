"""Replay the same request against the SDK's persistent session on restart."""

from contextlib import closing
from importlib import import_module
from pathlib import Path
from typing import Never

agents = import_module("agents")
responses = import_module("openai.types.responses")
agents.set_tracing_disabled(True)


def run(directory: Path, point: str, resume: bool) -> None:
    from evals.crash_compare.worker import hit, send

    @agents.function_tool(failure_error_function=None)
    def send_email() -> str:
        send(directory, point, resume)
        return "sent"

    class ScriptedModel(agents.Model):
        async def get_response(
            self, input: list[dict[str, object]], **_: object
        ) -> object:
            if any(item.get("type") == "function_call_output" for item in input):
                text = responses.ResponseOutputText(
                    type="output_text", text="Message sent.", annotations=[]
                )
                item = responses.ResponseOutputMessage(
                    type="message",
                    id="reply",
                    role="assistant",
                    status="completed",
                    content=[text],
                )
                hit(directory, point, resume, "model:after")
            else:
                item = responses.ResponseFunctionToolCall(
                    type="function_call",
                    call_id="mail",
                    name="send_email",
                    arguments="{}",
                )
            return agents.ModelResponse(
                output=[item], usage=agents.Usage(), response_id=None
            )

        def stream_response(self, **_: object) -> Never:
            raise NotImplementedError

    agent = agents.Agent(name="mailer", model=ScriptedModel(), tools=[send_email])
    with closing(agents.SQLiteSession("mail", directory / "session.db")) as session:
        result = agents.Runner.run_sync(agent, "Send message-1.", session=session)
        assert result.final_output == "Message sent."
