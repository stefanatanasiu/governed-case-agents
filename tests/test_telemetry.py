"""WP-02: one OpenTelemetry trace per case, holding the workflow's nodes, the agents, the decisions and the waits."""

import json

import pytest

pytest.importorskip("opentelemetry.sdk.trace", reason='needs the "telemetry" extra')

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from governed_case_agents.core import telemetry  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, start_matter  # noqa: E402


@pytest.fixture(scope="module")
def provider():
    """The process-wide provider: OpenTelemetry lets a process set it once, so later tests reuse it."""
    current = trace.get_tracer_provider()
    if not isinstance(current, TracerProvider):
        current = TracerProvider()
        trace.set_tracer_provider(current)
    return current


@pytest.fixture
def spans(provider):
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    yield memory
    memory.shutdown()


def of_case(spans, case_id):
    return [s for s in spans.get_finished_spans() if s.context.trace_id == telemetry.case_trace_id(case_id)]


def is_workflow_run(name):
    """agent-framework-core 1.25 renamed the workflow's own span from "workflow.run" to "invoke_workflow [name]"."""
    return name == "workflow.run" or name.split(" ")[0] == "invoke_workflow"


async def test_a_case_is_one_trace_across_lodging_and_resumption(make_runtime, filing, spans):
    await start_matter(make_runtime(), filing("EPO-2026-0002"))
    await decide(make_runtime(), "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    case = of_case(spans, "EPO-2026-0002")
    names = {s.name for s in case}
    assert {"case lodge", "case resume form_b_approval", "wait form_b_approval",
            "executor.process injection_gate", "executor.process filing_completeness",
            "executor.process registrar_gate", "invoke_agent filing_completeness", "execute_tool run_checklist",
            "decision injection_gate", "decision completeness_checks"} <= names
    assert any(is_workflow_run(name) for name in names), "the workflow's own span joins the case's trace"
    wait = next(s for s in case if s.name == "wait form_b_approval")
    assert wait.attributes["gca.role"] == "registrar" and wait.attributes["gca.court_wait_seconds"] >= 0
    gate = next(s for s in case if s.name == "decision injection_gate")
    assert gate.attributes["gca.decision.outcome"] == "clear" and gate.attributes["gca.case_id"] == "EPO-2026-0002"
    checks = next(s for s in case if s.name == "decision completeness_checks")
    assert checks.attributes["gca.decision.answer.cause_of_action"] == 0.99
    runs = [s for s in case if s.name.startswith("case ")]
    assert all(s.parent.span_id == runs[0].parent.span_id for s in runs), "every run hangs from the case"


async def test_spans_carry_no_party_text(make_runtime, filing, spans):
    document = filing("EPO-2026-0005")
    await start_matter(make_runtime(), document)
    exported = json.dumps([dict(s.attributes or {}) for s in of_case(spans, "EPO-2026-0005")], ensure_ascii=False)
    assert document.claimant.name not in exported and document.claim_description not in exported


def test_the_spans_file_returns_the_trace_of_one_case(tmp_path):
    path = tmp_path / "telemetry" / "spans.jsonl"
    local = TracerProvider()
    local.add_span_processor(SimpleSpanProcessor(telemetry.span_exporter(path)))
    tracer = local.get_tracer("test")
    for case_id in ("EPO-2026-0001", "EPO-2026-0002"):
        with (tracer.start_as_current_span("case lodge", context=telemetry.case_context(case_id)),
              tracer.start_as_current_span("workflow.run")):
            pass
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"cut short')
    spans = telemetry.read_trace(path, "EPO-2026-0001")
    assert [s["name"] for s in spans] == ["case lodge", "workflow.run"]
    assert spans[1]["parent_id"] == spans[0]["span_id"]
    assert spans[0]["trace_id"] == f"{telemetry.case_trace_id('EPO-2026-0001'):032x}"
    assert telemetry.read_trace(tmp_path / "missing.jsonl", "EPO-2026-0001") == []
