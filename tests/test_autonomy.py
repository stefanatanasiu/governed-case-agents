"""ADR-003 and WP-08: earned autonomy. Demotion is automatic; promotion takes effect only with a recorded approval."""

import json

import pytest

from governed_case_agents.core.audit import party_view, verify_chain
from governed_case_agents.core.policy import Mode
from governed_case_agents.scenarios.eu_payment_order.agent import AGENT_ID
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision, ScreeningDecision
from governed_case_agents.scenarios.eu_payment_order.workflow import (
    decide,
    record_review,
    review_screening,
    start_matter,
)

APPROVE = GateDecision(decision="approve", by="registrar-7")
REJECT = GateDecision(decision="reject", by="registrar-7")
BOARD = {"by": "board-1", "role": "governance_board"}


@pytest.fixture(autouse=True)
def demonstration(monkeypatch):
    """Thresholds a test can reach: a promotion after 3 agreed outcomes, drift over a window of 3."""
    monkeypatch.setenv("GCA_AUTONOMY_PROFILE", "demonstration")


def governed_mode(make_runtime):
    return make_runtime().engine.mode_for(AGENT_ID)


async def approved(make_runtime, filing, *case_ids):
    for case_id in case_ids:
        await start_matter(make_runtime(), filing(case_id))
        await decide(make_runtime(), case_id, APPROVE)


async def promoted(make_runtime, filing):
    await approved(make_runtime, filing, "EPO-2026-0002", "EPO-2026-0006", "EPO-2026-0008")
    (proposal,) = make_runtime().governance.proposals(status="pending")
    return make_runtime().governance.approve(proposal["proposal_id"], **BOARD)


def form_b(rt, case_id):
    return [m for m in rt.store.outbox(case_id) if m["kind"] == "form_b_notice"]


async def test_no_promotion_takes_effect_without_a_recorded_approval(make_runtime, filing):
    await approved(make_runtime, filing, "EPO-2026-0002", "EPO-2026-0006", "EPO-2026-0008")
    governance = make_runtime().governance
    (proposal,) = governance.proposals(status="pending")
    assert (proposal["from"], proposal["to"]) == ("pre_approval", "post_review")
    assert proposal["evidence"]["outcomes"] == 3 and proposal["evidence"]["agreed"] == 3
    assert governed_mode(make_runtime) is Mode.PRE_APPROVAL, "a proposal changes nothing"
    run = await start_matter(make_runtime(), filing("EPO-2026-0003"))
    assert run.state == "Deficient" and form_b(make_runtime(), "EPO-2026-0003") == []

    with pytest.raises(PermissionError):
        governance.approve(proposal["proposal_id"], by="registrar-7", role="registrar")
    change = governance.approve(proposal["proposal_id"], **BOARD)
    assert change["approved_by"] == {"kind": "human", "id": "board-1", "role": "governance_board"}
    rt = make_runtime()
    assert rt.engine.mode_for(AGENT_ID) is Mode.POST_REVIEW and rt.engine.version.endswith("|gov-1")
    run = await start_matter(rt, filing("EPO-2026-0005"))
    assert run.state == "AwaitingRectification" and len(form_b(rt, "EPO-2026-0005")) == 1, "the agent acts itself"
    events = rt.governance.audit.events("governance")
    assert [e["type"] for e in events] == ["gca.autonomy.proposed", "gca.autonomy.promotion"]
    assert verify_chain(events).ok
    assert "autonomy" not in json.dumps(party_view(rt.audit.events("EPO-2026-0002")))


async def test_a_critical_error_demotes_the_agent_with_no_human_action(make_runtime, filing):
    await promoted(make_runtime, filing)
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0003"))
    assert len(form_b(rt, "EPO-2026-0003")) == 1
    record_review(rt, "EPO-2026-0003", 0, outcome="incorrect", by="registrar-7", role="registrar")
    change = make_runtime().governance.changes()[-1]
    assert (change["kind"], change["from"], change["to"]) == ("demotion", "post_review", "pre_approval")
    assert change["by"]["kind"] == "system" and change["approved_by"] is None
    assert "critical" in change["reason"]
    rt = make_runtime()
    assert rt.engine.mode_for(AGENT_ID) is Mode.PRE_APPROVAL and rt.engine.version.endswith("|gov-2")
    run = await start_matter(rt, filing("EPO-2026-0005"))
    assert run.state == "Deficient" and form_b(rt, "EPO-2026-0005") == [], "a registrar approves again"
    monitored = [e for e in rt.audit.events("EPO-2026-0003") if e["type"] == "gca.autonomy.monitored"]
    assert monitored and "demoted from post_review to pre_approval" in monitored[-1]["data"]["summary"]


async def test_drift_demotes_the_agent(make_runtime, filing):
    for case_id in ("EPO-2026-0002", "EPO-2026-0003", "EPO-2026-0006"):
        await start_matter(make_runtime(), filing(case_id))
        assert governed_mode(make_runtime) is Mode.PRE_APPROVAL
        await decide(make_runtime(), case_id, REJECT)
    (change,) = make_runtime().governance.changes()
    assert (change["kind"], change["to"]) == ("demotion", "shadow") and change["reason"].startswith("drift")
    run = await start_matter(make_runtime(), filing("EPO-2026-0008"))
    assert run.state == "NeedsAttention" and "shadow mode" in run.outcome.detail


async def test_repeated_denials_demote_the_agent(make_runtime, filing):
    for number in range(1, 4):
        case_id = f"EPO-2026-0007-{number}"
        await start_matter(make_runtime(), filing("EPO-2026-0007").model_copy(update={"filing_id": case_id}))
        await review_screening(make_runtime(), case_id, ScreeningDecision(decision="release", by="registrar-7"))
    (change,) = make_runtime().governance.changes()
    assert change["kind"] == "demotion" and change["reason"] == "3 out-of-policy calls were blocked"
    assert governed_mode(make_runtime) is Mode.SHADOW


async def test_the_stop_button_sends_new_matters_to_people(make_runtime, filing):
    governance = make_runtime().governance
    with pytest.raises(PermissionError):
        governance.suspend(AGENT_ID, by="registrar-7", role="registrar", reason="")
    governance.suspend(AGENT_ID, reason="model provider incident", **BOARD)
    run = await start_matter(make_runtime(), filing("EPO-2026-0002"))
    assert run.state == "NeedsAttention" and "suspended" in run.outcome.detail
    assert make_runtime().governance.monitor(AGENT_ID) is None, "only a person lifts a suspension"
    make_runtime().governance.reinstate(AGENT_ID, **BOARD)
    assert governed_mode(make_runtime) is Mode.PRE_APPROVAL
    kinds = [c["kind"] for c in make_runtime().governance.changes()]
    assert kinds == ["suspension", "reinstatement"]


def test_a_run_can_still_override_the_governed_mode(make_runtime):
    rt = make_runtime(mode="post_review")
    assert rt.engine.mode_for(AGENT_ID) is Mode.POST_REVIEW and rt.governance.mode(AGENT_ID) is Mode.PRE_APPROVAL
