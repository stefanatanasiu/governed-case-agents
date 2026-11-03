"""WP-02: cost per case, latency per step, waits at gates, overrides and stage times, from records and the audit."""

from datetime import timedelta

import pytest

from governed_case_agents.core.clock import CourtClock
from governed_case_agents.scenarios.eu_payment_order import operations
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, start_matter

PRICES = operations.Prices(generative_per_million_tokens=3.0, decision_per_million_tokens=0.04,
                           translation_per_million_characters=9.0)


def test_only_measured_usage_is_priced():
    record = {"model_runs": [{"agent": "filing_completeness", "seconds": 2.0, "total_tokens": 3000},
                             {"agent": "allocation", "seconds": 1.0, "total_tokens": None}],
              "screenings": [{"outcome": "clear", "input_tokens": 370, "output_tokens": 1, "seconds": 0.4}],
              "decision_checks": [{"outcome": "answered", "input_tokens": 420, "output_tokens": 2, "seconds": 0.5},
                                  {"outcome": "settled"}],
              "translation": {"engine": "azure-ai-translator-3.0", "characters": 1000}}
    cost = operations.case_cost(record, PRICES)
    assert cost["parts"] == pytest.approx({"generative": 0.009, "decision": 793 / 1e6 * 0.04, "translation": 0.009})
    assert cost["measured"] and cost["decisions"] == 2 and cost["measured_runs"] == 1
    recorded = {**record, "translation": {"engine": "recorded-azure-ai-translator", "characters": 1000}}
    assert operations.case_cost(recorded, PRICES)["parts"]["translation"] == 0
    assert not operations.case_cost({"model_runs": [{"agent": "x", "seconds": 1, "total_tokens": None}]},
                                    PRICES)["measured"]
    assert operations.step_latencies(record) == {"agent: filing_completeness": [2.0], "agent: allocation": [1.0],
                                                 "decision: injection gate": [0.4],
                                                 "decision: completeness checks": [0.5]}


def test_percentiles_use_the_nearest_rank():
    assert operations.percentile(range(1, 101), 95) == 95
    assert operations.percentile([3.0], 95) == 3.0 and operations.percentile([], 95) is None


async def test_waits_overrides_and_stage_times_come_from_the_audit_trail(tmp_path, make_runtime, filing):
    await start_matter(make_runtime(), filing("EPO-2026-0002"))
    CourtClock(tmp_path / "state" / "clock.json").advance(timedelta(hours=2))
    await decide(make_runtime(), "EPO-2026-0002", GateDecision(decision="reject", by="registrar-7"))
    rt = make_runtime()
    record, events = rt.store.get("EPO-2026-0002"), rt.audit.events("EPO-2026-0002")
    (wait,) = operations.gate_waits(events)
    assert wait["gate"] == "form_b_approval" and wait["seconds"] >= 7200 and wait["role"] == "registrar"
    assert operations.overrides(events) == [{"gate": "form_b_approval", "decision": "reject", "overridden": True}]
    assert any(stay["state"] == "Deficient" and stay["seconds"] >= 7200 for stay in operations.stage_times(events))
    summary = operations.summarize({"EPO-2026-0002": (record, events)}, PRICES)
    assert summary["overrides"] == {"decided": 1, "overridden": 1, "rate": 1.0,
                                    "by_gate": {"form_b_approval": {"decided": 1, "overridden": 1}}}
    assert summary["cost"]["per_case"] is None, "the scripted stand-ins use no tokens, so nothing is priced"
    assert summary["by_state"] == {"NeedsAttention": 1}
    assert [d.name for d in summary["waits"]] == ["form_b_approval"]
    assert {"agent: filing_completeness", "decision: injection gate"} <= {d.name for d in summary["steps"]}
