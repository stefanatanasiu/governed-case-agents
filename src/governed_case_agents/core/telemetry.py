"""Telemetry (WP-02, plan §9): OpenTelemetry traces keyed by case.

Agent Framework instruments agent runs, model calls, tool calls and workflow nodes with OpenTelemetry. This module
adds the case. Every run of a matter's workflow, whether it lodges the matter or resumes it after a gate, is wrapped
in a span that carries the case ID, and the trace ID is derived from the case ID. The whole life of a case is
therefore one trace, however many processes and days it spans. Waits at gates and calibrated decisions get spans of
their own.

`configure()` sets up the providers once per process, through Agent Framework's `configure_otel_providers`: a
JSON-lines exporter next to the case records, which the console reads to draw a case's trace, plus OTLP when the
standard OTEL_EXPORTER_OTLP_* settings are present (the AI Toolkit's trace viewer in VS Code, an Aspire dashboard,
or Application Insights through a collector). Until a provider is configured, every span here is a no-op. Spans
carry metadata only: Agent Framework's sensitive-data capture stays off, so no prompt or party text is exported.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, Span, SpanContext, SpanKind, TraceFlags

from . import statefs

TRACER_NAME = "governed_case_agents"
SPANS_FILE = Path("telemetry") / "spans.jsonl"
log = logging.getLogger(__name__)
_configured: Path | None = None


def _case_key(case_id: str) -> str:
    """The case, within the demonstration session if there is one (core/statefs.session), so that the same case ID in
    two sessions gives two traces."""
    current = statefs.session()
    return f"{current}/{case_id}" if current else case_id


def case_trace_id(case_id: str) -> int:
    """The trace ID of a case. It is the same in every process, so all the runs of a case join one trace."""
    return int(hashlib.sha256(f"gca-case:{_case_key(case_id)}".encode()).hexdigest()[:32], 16) or 1


def case_context(case_id: str) -> otel_context.Context:
    """A context whose remote parent stands for the case: spans started in it belong to the case's trace."""
    root = int(hashlib.sha256(f"gca-case-root:{_case_key(case_id)}".encode()).hexdigest()[:16], 16) or 1
    parent = SpanContext(trace_id=case_trace_id(case_id), span_id=root, is_remote=True,
                         trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return trace.set_span_in_context(NonRecordingSpan(parent))


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER_NAME)


def _attributes(values: Mapping[str, Any]) -> dict[str, Any]:
    """OpenTelemetry takes strings, numbers, booleans and lists of them; anything else is dropped or stringified."""
    clean: dict[str, Any] = {}
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, str | bool | int | float):
            clean[key] = value
        elif isinstance(value, list | tuple) and all(isinstance(item, str | bool | int | float) for item in value):
            clean[key] = list(value)
        else:
            clean[key] = json.dumps(value, default=str)
    return clean


@contextmanager
def case_run(case_id: str, operation: str, **attributes: Any) -> Iterator[Span]:
    """One run of a matter's workflow: a span in the case's trace, with Agent Framework's spans inside it."""
    with tracer().start_as_current_span(f"case {operation}", context=case_context(case_id), kind=SpanKind.INTERNAL,
                                        attributes=_attributes({"gca.case_id": case_id, "gca.operation": operation,
                                                                **attributes})) as span:
        yield span


@contextmanager
def step(name: str, **attributes: Any) -> Iterator[Span]:
    """A step inside the current run that Agent Framework does not instrument itself, such as a calibrated decision."""
    with tracer().start_as_current_span(name, attributes=_attributes(attributes)) as span:
        yield span


def record_span(name: str, case_id: str, *, start: datetime, end: datetime, **attributes: Any) -> None:
    """A span for something that has already happened, such as a wait at a gate, placed in the case's trace."""
    span = tracer().start_span(name, context=case_context(case_id), start_time=int(start.timestamp() * 1e9),
                               attributes=_attributes({"gca.case_id": case_id, **attributes}))
    span.end(end_time=int(end.timestamp() * 1e9))


def _span_record(span: Any) -> dict[str, Any]:
    context, parent = span.get_span_context(), span.parent
    return {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}",
            "parent_id": f"{parent.span_id:016x}" if parent else None, "name": span.name,
            "start": span.start_time, "end": span.end_time, "status": span.status.status_code.name,
            "attributes": dict(span.attributes or {})}


def span_exporter(path: Path) -> Any:
    """A span exporter that appends finished spans to a JSON-lines file: span metadata only, never content.

    It needs the OpenTelemetry SDK, from the "telemetry" extra, so it is built on demand: the rest of this module
    only needs the API, which every install has.
    """
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class JsonLinesSpanExporter(SpanExporter):
        def __init__(self) -> None:
            self.path = Path(path)
            self._lock = threading.Lock()

        def export(self, spans: Sequence[Any]) -> SpanExportResult:
            lines = "".join(json.dumps(_span_record(span), default=str) + "\n" for span in spans)
            try:
                with self._lock:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as fh:
                        fh.write(lines)
            except OSError:
                return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

    return JsonLinesSpanExporter()


def configure(state_dir: Path, *, service_name: str = "governed-case-agents") -> Path | None:
    """Set up tracing once per process. Returns the spans file, or None without the "telemetry" extra.

    With APPLICATIONINSIGHTS_CONNECTION_STRING set and the "azure" extra installed, spans also go to Application
    Insights, where each case is one end-to-end transaction (WP-03).
    """
    global _configured
    if _configured is not None:
        return _configured
    try:
        from agent_framework.observability import configure_otel_providers

        exporter = span_exporter(Path(state_dir) / SPANS_FILE)
    except ImportError:
        log.info("Tracing is off: install the 'telemetry' extra for OpenTelemetry traces")
        return None
    exporters = [exporter]
    connection = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if connection:
        try:
            from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter

            credential = None
            if os.environ.get("GCA_TELEMETRY_ENTRA"):  # ingestion with the managed identity, not a key
                from azure.identity import DefaultAzureCredential

                credential = DefaultAzureCredential()
            exporters.append(AzureMonitorTraceExporter(connection_string=connection, credential=credential))
        except ImportError:
            log.warning("APPLICATIONINSIGHTS_CONNECTION_STRING is set, but the 'azure' extra is not installed")
    configure_otel_providers(service_name=service_name, exporters=exporters, enable_sensitive_data=False)
    _configured = exporter.path
    return _configured


def flush() -> None:
    """Export the spans still buffered, so a trace read straight after a run is complete."""
    provider = trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):
        provider.force_flush()


def read_trace(path: Path, case_id: str) -> list[dict[str, Any]]:
    """The spans of one case from the JSON-lines file, in start order."""
    wanted = f"{case_trace_id(case_id):032x}"
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    spans = []
    for line in lines:
        try:
            span = json.loads(line)
        except json.JSONDecodeError:
            continue  # a line cut short by a crash
        if span.get("trace_id") == wanted:
            spans.append(span)
    parents = {span["span_id"]: span.get("parent_id") for span in spans}

    def depth(span: dict[str, Any]) -> int:
        level, parent, seen = 0, span.get("parent_id"), set()
        while parent in parents and parent not in seen:
            seen.add(parent)
            level, parent = level + 1, parents[parent]
        return level

    # Starts, and even ends, can tie at the clock's resolution: the enclosing span, which ends last, goes first, and
    # a parent always goes before its children.
    return sorted(spans, key=lambda span: (span["start"] or 0, -(span["end"] or 0), depth(span)))
