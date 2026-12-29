import hashlib
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager

from opentelemetry import trace
from opentelemetry.context import Context

from dqx.runtime.types import Run, ToolCall

_tracer: trace.Tracer = trace.NoOpTracer()


def configure() -> None:
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return

    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource({"service.name": "dqx"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    global _tracer
    _tracer = provider.get_tracer("dqx")


@contextmanager
def _span(
    operation: str,
    name: str,
    attributes: dict[str, str | int],
    kind: trace.SpanKind = trace.SpanKind.INTERNAL,
    context: Context | None = None,
) -> Iterator[trace.Span]:
    # Both SDK defaults include the exception text, which may contain payloads.
    with _tracer.start_as_current_span(
        f"{operation} {name}",
        kind=kind,
        context=context,
        attributes={"gen_ai.operation.name": operation, **attributes},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except Exception:
            span.set_status(trace.StatusCode.ERROR)
            raise


def run_span(run: Run) -> AbstractContextManager[trace.Span]:
    # Derive a common non-recording parent so a new process can rejoin the trace.
    digest = hashlib.sha256(run.turn.id.encode()).digest()
    parent = trace.SpanContext(
        trace_id=int.from_bytes(digest[:16]),
        span_id=int.from_bytes(digest[16:24]),
        is_remote=False,
        trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
    )
    name = next(
        (
            e.data["bot"]["name"]
            for e in run.history()
            if e.turn == run.turn.id and e.type == "turn.queued" and "bot" in e.data
        ),
        "dqx",
    )
    return _span(
        "invoke_agent",
        name,
        {
            "gen_ai.agent.name": name,
            "dqx.turn.id": run.turn.id,
            "dqx.run.number": run.number,
        },
        context=trace.set_span_in_context(trace.NonRecordingSpan(parent)),
    )


def model_span(model_name: str) -> AbstractContextManager[trace.Span]:
    return _span(
        "chat", model_name, {"gen_ai.request.model": model_name}, trace.SpanKind.CLIENT
    )


def tool_span(call: ToolCall) -> AbstractContextManager[trace.Span]:
    return _span(
        "execute_tool",
        call.name,
        {
            "gen_ai.tool.name": call.name,
            "gen_ai.tool.call.id": call.execution_id,
        },
    )
