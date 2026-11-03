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


def test_the_message_gate_is_the_courts_cost_and_the_firms_agents_are_not():
    record = {"model_runs": [{"agent": "scheduling", "seconds": 4.0, "total_tokens": 2000}],
              "hearing_rounds": [{"parties": {
                  "claimant": {"firm": "firm-kowalski", "seconds": 9.0, "screening": {
                      "outcome": "clear", "input_tokens": 300, "output_tokens": 1, "seconds": 0.3}},
                  "defendant": {"channel": "portal", "screening": {"outcome": "empty", "flagged": False}}}}]}
    cost = operations.case_cost(record, PRICES)
    assert cost["decisions"] == 1 and cost["decision_tokens"] == 301 and cost["tokens"] == 2000
    assert operations.step_latencies(record) == {"agent: scheduling": [4.0], "decision: message gate": [0.3]}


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


def event(kind, minute, decision=None, **details):
    return {"type": f"gca.{kind}", "time": f"2026-11-03T10:{minute:02d}:00+00:00",
            "data": {"decision": decision, "details": details, "actor": {"kind": "human", "role": "registrar"}}}


def test_scheduling_measures_rounds_time_to_agreement_overrides_and_adjournments():
    events = [event("hearing.offered", 0, round=1), event("hearing.resolved", 1, round=1, slot_id=None),
              event("hearing.offered", 1, round=2), event("hearing.resolved", 3, round=2, slot_id="s2"),
              event("gate.requested", 3, gate="hearing_booking", proposal_id="p1"),
              event("gate.decided", 5, "reject", gate="hearing_booking", proposal_id="p1"),
              event("hearing.offered", 6, round=3), event("hearing.resolved", 7, round=3, slot_id="s3"),
              event("gate.decided", 8, "approve", gate="hearing_booking", proposal_id="p2"),
              # After an adjournment, a new negotiation in which no slot suits everyone: the court sets the date.
              event("hearing.offered", 20, round=1), event("hearing.resolved", 21, round=1, slot_id=None),
              event("hearing.offered", 21, round=2), event("hearing.resolved", 22, round=2, slot_id=None),
              event("hearing.offered", 22, round=3), event("hearing.resolved", 23, round=3, slot_id=None),
              event("gate.requested", 23, gate="hearing_booking", exception=True),
              event("gate.decided", 24, "approve", gate="hearing_booking", proposal_id=None)]
    assert operations.negotiations(events) == [{"rounds": 3, "outcome": "agreed", "seconds": 420.0},
                                               {"rounds": 3, "outcome": "court_set", "seconds": None}]
    assert [(o["decision"], o["overridden"]) for o in operations.overrides(events)] == [("reject", True),
                                                                                        ("approve", False)]
    record = {"state": "HearingScheduled", "hearing": {"date": "2026-12-01"}, "adjourned": [{"date": "2026-11-26"}]}
    scheduling = operations.summarize({"EPO-2026-0001": (record, events)}, PRICES)["scheduling"]
    assert (scheduling["agreed"], scheduling["court_set"], scheduling["rounds"]) == (1, 1, {3: 2})
    assert scheduling["to_agreement"].p50 == 420.0 and scheduling["adjournment_rate"] == 0.5
