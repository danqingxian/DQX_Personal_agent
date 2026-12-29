from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from dqx.harness import tracing
from dqx.runtime.types import Replay, Run, ToolCall


def test_off_without_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    tracing.configure()
    with tracing.model_span("fake") as span:
        assert not span.is_recording()


def test_resume_keeps_trace_and_never_exports_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    private = "private-message"
    call = ToolCall(
        "execution", "first", private, "write_file", {"content": private}, Replay.SAFE
    )
    run = Mock(
        spec=Run, history=list, turn=Mock(id="first", request_id=private), number=1
    )
    for number in (1, 2):
        provider = TracerProvider(shutdown_on_exit=False)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        monkeypatch.setattr(tracing, "_tracer", provider.get_tracer("dqx"))
        run.number = number
        with tracing.run_span(run):
            if number == 1:
                with tracing.model_span("fake") as span:
                    span.set_attribute("gen_ai.usage.input_tokens", 19)
            else:
                with pytest.raises(ValueError), tracing.tool_span(call):
                    raise ValueError(private)

    with tracing.run_span(
        Mock(spec=Run, history=list, turn=Mock(id="another"), number=1)
    ):
        pass
    model, first, tool, resumed, other = exporter.get_finished_spans()
    assert first.context and resumed.context and other.context
    assert first.context.trace_id == resumed.context.trace_id != other.context.trace_id
    assert first.context.span_id != resumed.context.span_id
    assert model.parent == first.context and tool.parent == resumed.context
    assert model.attributes and model.attributes["gen_ai.usage.input_tokens"] == 19
    assert tool.status.status_code == trace.StatusCode.ERROR
    assert all(private not in span.to_json() for span in exporter.get_finished_spans())
