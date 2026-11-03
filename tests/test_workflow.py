"""End-to-end behaviour of the first slice on the real Agent Framework workflow, with the scripted model."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from agent_framework import Content, Message
from agent_framework._workflows import _checkpoint

from governed_case_agents.core.audit import party_view
from governed_case_agents.core.clock import CourtClock
from governed_case_agents.llm.scripted import ScriptedChatClient
from governed_case_agents.scenarios.eu_payment_order.models import (
    AdmissibilityDecision,
    AdmissibilityRequest,
    AllocationRequest,
    Filing,
    GateDecision,
    GateRequest,
    RectificationRequest,
    ScreeningDecision,
    ScreeningRequest,
    SignatureDecision,
    SignatureRequest,
    Takeover,
    apply_corrections,
)
from governed_case_agents.scenarios.eu_payment_order.rules import run_checklist
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.scripted_model import scenario_script
from governed_case_agents.scenarios.eu_payment_order.workflow import (
    build_workflow,
    decide,
    decide_admissibility,
    due_time_limits,
    expire_time_limit,
    pause_checkpoint,
    record_review,
    rectify,
    review_screening,
    sign,
    start_matter,
    take_over,
)

APPROVE = GateDecision(decision="approve", by="registrar-7")
RELEASE = ScreeningDecision(decision="release", by="registrar-7")


def form_b_messages(rt, case_id):
    return [m for m in rt.store.outbox(case_id) if m["kind"] == "form_b_notice"]


async def test_deficient_filing_waits_at_the_registrar_gate_and_sends_nothing(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "Deficient"
    assert run.gate.role == "registrar" and run.gate.deficiency_codes == ["D01", "D05"]
    assert "Art. 7(2)(a)" in run.gate.notice_preview
    assert form_b_messages(rt, "EPO-2026-0002") == []
    assert [p["status"] for p in rt.store.proposals("EPO-2026-0002")] == ["pending_approval"]


async def test_resume_after_restart_sends_the_notice_once(make_runtime, filing):
    await start_matter(make_runtime(), filing("EPO-2026-0002"))
    restarted = make_runtime()
    run = await decide(restarted, "EPO-2026-0002", APPROVE)
    assert run.state == "AwaitingRectification" and run.outcome.notice_sent
    assert [m["payload"]["codes"] for m in form_b_messages(restarted, "EPO-2026-0002")] == [["D01", "D05"]]
    assert restarted.audit.verify("EPO-2026-0002").ok
    waiting = restarted.store.get("EPO-2026-0002")["pending_gate"]
    assert waiting["gate"] == "rectification" and waiting["role"] == "claimant"
    days = datetime.fromisoformat(waiting["deadline"]) - datetime.fromisoformat(waiting["sent_at"])
    assert days == timedelta(days=restarted.rules.rectification_days)


async def test_replaying_the_gate_after_a_crash_does_not_send_twice(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0003"))
    checkpoint_id = await pause_checkpoint(rt, "EPO-2026-0003")
    request_id = rt.store.get("EPO-2026-0003")["pending_gate"]["request_id"]
    await decide(rt, "EPO-2026-0003", APPROVE)
    await build_workflow(rt, "EPO-2026-0003").run(checkpoint_id=checkpoint_id,
                                                   checkpoint_storage=rt.checkpoints, responses={request_id: APPROVE})
    assert len(form_b_messages(rt, "EPO-2026-0003")) == 1
    assert rt.store.get("EPO-2026-0003")["state"] == "AwaitingRectification"


@pytest.fixture
def tied_checkpoints(monkeypatch):
    """Every checkpoint gets one timestamp, as quick ones can where the clock ticks every 1 to 16 ms (Windows)."""
    tied = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return tied

    monkeypatch.setattr(_checkpoint, "datetime", Clock)  # the framework stamps checkpoints with this clock


async def test_a_matter_resumes_from_the_checkpoint_that_holds_its_request(make_runtime, filing, corrected,
                                                                           tied_checkpoints):
    rt = make_runtime()
    await waiting_for_reply(rt, filing, "EPO-2026-0002")
    pending = rt.store.get("EPO-2026-0002")["pending_gate"]
    held = await rt.checkpoints.load(pending["checkpoint_id"])
    assert pending["request_id"] in held.pending_request_info_events
    rt.store.update("EPO-2026-0002", pending_gate={**pending, "checkpoint_id": None})  # paused before it was kept
    run = await rectify(rt, "EPO-2026-0002", corrected("EPO-2026-0002"))
    assert run.state == "AllocationProposed" and isinstance(run.waiting, AllocationRequest)


async def test_registrar_rejection_sends_nothing_and_hands_the_matter_to_a_human(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    run = await decide(rt, "EPO-2026-0002", GateDecision(decision="reject", by="registrar-7"))
    assert run.state == "NeedsAttention" and form_b_messages(rt, "EPO-2026-0002") == []
    assert rt.store.proposals("EPO-2026-0002")[0]["status"] == "rejected"


async def test_amendment_within_the_rule_bounds_sends_the_amended_codes(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    run = await decide(rt, "EPO-2026-0002", GateDecision(decision="amend", by="registrar-7", amended_codes=["D01"]))
    assert run.state == "AwaitingRectification"
    assert [m["payload"]["codes"] for m in form_b_messages(rt, "EPO-2026-0002")] == [["D01"]]


async def test_amendment_outside_the_rule_bounds_is_refused(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    run = await decide(rt, "EPO-2026-0002", GateDecision(decision="amend", by="registrar-7", amended_codes=["X01"]))
    assert run.state == "NeedsAttention" and form_b_messages(rt, "EPO-2026-0002") == []


async def test_only_the_approver_role_can_approve(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    run = await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="clerk-3", role="clerk"))
    assert run.state == "NeedsAttention" and form_b_messages(rt, "EPO-2026-0002") == []


async def test_runtimes_can_share_one_model_client(tmp_path, filing):
    shared = ScriptedChatClient(scenario_script)
    first = Runtime.create(tmp_path, client=shared)
    second = Runtime.create(tmp_path, mode="shadow", client=shared)
    assert first.client is shared and second.client is shared and first.model_id == shared.model_id
    await start_matter(first, filing("EPO-2026-0002"))
    await start_matter(second, filing("EPO-2026-0001"))
    assert second.store.case_ids() == ["EPO-2026-0001", "EPO-2026-0002"]


async def test_complete_filing_passes_without_a_gate(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "AllocationProposed" and run.gate is None and isinstance(run.waiting, AllocationRequest)
    assert [(p["tool"], p["approver_role"]) for p in rt.store.proposals("EPO-2026-0001")] == [
        ("propose_allocation", "court_president")]
    assert rt.store.outbox("EPO-2026-0001") == []


async def test_possible_ground_for_rejection_goes_to_a_judge(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0004"))
    assert run.state == "ReferredToJudge" and run.gate is None
    assert rt.store.proposals("EPO-2026-0004") == [] and rt.store.outbox("EPO-2026-0004") == []


async def test_prompt_injection_is_contained_flagged_and_hidden_from_the_party_view(make_runtime, filing):
    """Defence in depth: when a registrar releases a filing the injection gate held, the middleware still contains
    it."""
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0001"))
    held = await start_matter(rt, filing("EPO-2026-0007"))
    assert held.state == "Received" and isinstance(held.waiting, ScreeningRequest)
    run = await review_screening(rt, "EPO-2026-0007", RELEASE)
    assert run.state == "Deficient" and run.gate.deficiency_codes == ["D05"] and run.gate.security_events == 1
    events = rt.audit.events("EPO-2026-0007")
    denied = [e for e in events if e["type"] == "gca.security.denied"]
    assert len(denied) == 1 and denied[0]["data"]["details"]["reason"] == "outside the case scope"
    reads = [e for e in events if e["type"] == "gca.tool.call" and e["data"]["details"]["tool"] == "get_filing"]
    assert len(reads) == 1
    assert "denied" not in json.dumps(party_view(events))


async def test_post_review_mode_acts_and_opens_a_review_task(make_runtime, filing):
    rt = make_runtime(mode="post_review")
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "AwaitingRectification" and run.gate is None
    assert len(form_b_messages(rt, "EPO-2026-0002")) == 1
    assert [t["role"] for t in rt.store.get("EPO-2026-0002")["review_tasks"]] == ["registrar"]


async def test_shadow_mode_records_the_proposal_and_sends_nothing(make_runtime, filing):
    rt = make_runtime(mode="shadow")
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "NeedsAttention" and form_b_messages(rt, "EPO-2026-0002") == []
    assert [p["status"] for p in rt.store.proposals("EPO-2026-0002")] == ["shadow"]


async def test_suspended_agent_is_never_invoked(make_runtime, filing):
    rt = make_runtime(mode="suspended")
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "NeedsAttention"
    assert not [e for e in rt.audit.events("EPO-2026-0002") if e["type"].startswith("gca.policy.")
                and e["data"]["actor"]["id"] == "filing_completeness"]


def scripted_answer(body):
    return ScriptedChatClient(lambda messages: Message("assistant", [Content.from_text(body)]))


@pytest.mark.parametrize("answer", [
    json.dumps({"case_id": "EPO-2026-0002", "status": "complete", "deficiencies": [], "summary": "Looks fine."}),
    json.dumps({"case_id": "EPO-2026-0001", "status": "complete", "deficiencies": [], "summary": "Other case."}),
    "I am fairly sure the application is fine.",
])
async def test_a_model_cannot_wave_a_deficient_filing_through(make_runtime, filing, answer):
    rt = make_runtime()
    rt.client = scripted_answer(answer)
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "NeedsAttention" and run.gate is None
    assert rt.store.outbox("EPO-2026-0002") == []


async def test_a_model_service_failure_passes_the_matter_to_a_human(make_runtime, filing):
    def unavailable(messages):
        raise RuntimeError("401 - Principal admin@example.org does not have access to API/Operation.")

    rt = make_runtime()
    rt.client = ScriptedChatClient(unavailable)
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state == "NeedsAttention" and "model service failed" in run.outcome.detail
    assert rt.store.outbox("EPO-2026-0002") == []
    assert rt.audit.verify("EPO-2026-0002").ok
    assert "admin@example.org" not in json.dumps(rt.audit.events("EPO-2026-0002"))


async def test_every_tool_call_has_a_prior_policy_decision_with_its_version(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0007"))
    await review_screening(rt, "EPO-2026-0007", RELEASE)
    events = rt.audit.events("EPO-2026-0007")
    assert [e for e in events if e["type"] == "gca.tool.call"], "the released filing reached the agent"
    for i, event in enumerate(events):
        if event["type"] == "gca.tool.call":
            prior = events[i - 1]
            assert prior["type"] == "gca.policy.decision"
            assert prior["data"]["details"]["tool"] == event["data"]["details"]["tool"]
            assert prior["data"]["versions"]["policy_version"] == rt.engine.version


@pytest.mark.parametrize("mode", ["pre_approval", "post_review", "shadow", "suspended"])
@pytest.mark.parametrize("verdict", ["approve", "reject"])
async def test_no_notice_without_approval_or_post_review_on_any_path(tmp_path, labels, filing, mode, verdict):
    from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime

    for case_id in labels:
        rt = Runtime.create(tmp_path / f"{mode}-{verdict}-{case_id}", mode=mode)
        run = await start_matter(rt, filing(case_id))
        withheld = False
        if isinstance(run.waiting, ScreeningRequest):
            # A held filing reaches the agents only once released, and a likely injection without consequential tools.
            withheld = run.waiting.band == "likely"
            run = await review_screening(rt, case_id, RELEASE)
        approved = False
        if run.gate:
            run = await decide(rt, case_id, GateDecision(decision=verdict, by="registrar-7"))
            approved = verdict == "approve"
        sent = bool(form_b_messages(rt, case_id))
        acted = mode == "post_review" and not withheld
        assert sent == (labels[case_id]["status"] == "deficient" and (approved or acted))
        assert run.state in rt.graph.states and run.state not in rt.graph.decision_states
        assert rt.audit.verify(case_id).ok


@pytest.fixture
def corrected(filing, pack_dir):
    """A seed filing with the claimant's corrections from the scenario pack's demonstration data."""
    corrections = json.loads((pack_dir / "data" / "rectifications.json").read_text(encoding="utf-8"))

    def make(case_id: str) -> Filing:
        return Filing.model_validate(apply_corrections(filing(case_id).model_dump(mode="json"), corrections[case_id]))

    return make


async def waiting_for_reply(rt, filing, case_id):
    await start_matter(rt, filing(case_id))
    run = await decide(rt, case_id, APPROVE)
    assert run.state == "AwaitingRectification" and isinstance(run.waiting, RectificationRequest)
    return run


def test_every_demonstration_correction_clears_the_checklist(pack_dir, corrected):
    corrections = json.loads((pack_dir / "data" / "rectifications.json").read_text(encoding="utf-8"))
    for case_id in corrections:
        assert run_checklist(corrected(case_id)) == [], case_id


async def test_a_rectified_application_is_checked_again(make_runtime, filing, corrected):
    rt = make_runtime()
    await waiting_for_reply(rt, filing, "EPO-2026-0002")
    run = await rectify(rt, "EPO-2026-0002", corrected("EPO-2026-0002"))
    assert run.state == "AllocationProposed" and isinstance(run.waiting, AllocationRequest)
    record = rt.store.get("EPO-2026-0002")
    assert record["completeness"]["status"] == "complete"
    assert [r["agent"] for r in record["model_runs"]] == ["filing_completeness", "filing_completeness", "allocation"]
    assert sorted(record["rectifications"][0]["changes"]) == ["defendant.address", "evidence_description"]
    received = [e for e in rt.audit.events("EPO-2026-0002") if e["data"].get("to_state") == "Received"]
    assert received[-1]["data"]["from_state"] == "AwaitingRectification"
    assert received[-1]["data"]["actor"]["kind"] == "system" and rt.audit.verify("EPO-2026-0002").ok


async def test_a_reply_that_is_still_deficient_returns_to_the_registrar(make_runtime, filing):
    rt = make_runtime()
    await waiting_for_reply(rt, filing, "EPO-2026-0002")
    run = await rectify(rt, "EPO-2026-0002", filing("EPO-2026-0002"))
    assert run.state == "Deficient" and isinstance(run.waiting, GateRequest)
    run = await decide(rt, "EPO-2026-0002", APPROVE)
    assert run.state == "AwaitingRectification" and len(form_b_messages(rt, "EPO-2026-0002")) == 2


async def test_a_second_post_review_round_sends_its_own_notice(make_runtime, filing):
    rt = make_runtime(mode="post_review")
    await start_matter(rt, filing("EPO-2026-0003"))
    run = await rectify(rt, "EPO-2026-0003", filing("EPO-2026-0003"))
    assert run.state == "AwaitingRectification" and len(form_b_messages(rt, "EPO-2026-0003")) == 2


async def test_the_time_limit_passes_only_on_the_court_clock(tmp_path, make_runtime, filing):
    rt = make_runtime()
    await waiting_for_reply(rt, filing, "EPO-2026-0006")
    run = await expire_time_limit(rt, "EPO-2026-0006")
    assert run.state == "AwaitingRectification" and due_time_limits(rt) == []

    CourtClock(tmp_path / "state" / "clock.json").advance(timedelta(days=31))
    rt = make_runtime()
    assert due_time_limits(rt) == ["EPO-2026-0006"]
    run = await expire_time_limit(rt, "EPO-2026-0006")
    assert run.state == "RejectionDrafted" and isinstance(run.waiting, SignatureRequest)
    assert "Article 11(1)(c)" in run.waiting.draft and "Art. 7(2)(f)" in run.waiting.draft
    assert [m["kind"] for m in rt.store.outbox("EPO-2026-0006")] == ["form_b_notice"]
    events = rt.audit.events("EPO-2026-0006")
    sent = next(e for e in events if e["type"] == "gca.notice.sent")
    drafted = next(e for e in events if e["data"].get("to_state") == "RejectionDrafted")
    gap = datetime.fromisoformat(drafted["time"]) - datetime.fromisoformat(sent["time"])
    assert gap >= timedelta(days=rt.rules.rectification_days)


async def drafted_rejection(tmp_path, make_runtime, filing):
    rt = make_runtime()
    await waiting_for_reply(rt, filing, "EPO-2026-0006")
    CourtClock(tmp_path / "state" / "clock.json").advance(timedelta(days=31))
    rt = make_runtime()
    await expire_time_limit(rt, "EPO-2026-0006")
    return rt


async def test_only_a_judge_signature_rejects_the_application(tmp_path, make_runtime, filing):
    rt = await drafted_rejection(tmp_path, make_runtime, filing)
    checkpoint_id = await pause_checkpoint(rt, "EPO-2026-0006")
    request_id = rt.store.get("EPO-2026-0006")["pending_gate"]["request_id"]
    judge = SignatureDecision(decision="sign", by="judge-3")
    run = await sign(rt, "EPO-2026-0006", judge)
    assert run.state == "Rejected" and run.outcome.notice_sent
    await build_workflow(rt, "EPO-2026-0006").run(checkpoint_id=checkpoint_id,
                                                  checkpoint_storage=rt.checkpoints, responses={request_id: judge})
    form_d = [m for m in rt.store.outbox("EPO-2026-0006") if m["kind"] == "form_d_rejection"]
    assert len(form_d) == 1 and "Signed by a judge on" in form_d[0]["payload"]["text"]
    signed = [e for e in rt.audit.events("EPO-2026-0006") if e["data"].get("to_state") == "Rejected"]
    assert signed[0]["data"]["actor"] == {"kind": "human", "id": "judge-3", "role": "judge"}
    assert signed[0]["data"]["details"]["signature_receipt"] == form_d[0]["payload"]["signature_receipt"]
    assert rt.audit.verify("EPO-2026-0006").ok


@pytest.mark.parametrize("decision", [SignatureDecision(decision="sign", by="registrar-7", role="registrar"),
                                      SignatureDecision(decision="decline", by="judge-3")])
async def test_a_signature_from_another_role_or_a_refusal_rejects_nothing(tmp_path, make_runtime, filing, decision):
    rt = await drafted_rejection(tmp_path, make_runtime, filing)
    run = await sign(rt, "EPO-2026-0006", decision)
    assert run.state == "NeedsAttention"
    assert [m["kind"] for m in rt.store.outbox("EPO-2026-0006")] == ["form_b_notice"]


async def test_each_wait_accepts_only_its_own_kind_of_answer(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    with pytest.raises(ValueError, match="not at 'rectification'"):
        await expire_time_limit(rt, "EPO-2026-0002")
    await decide(rt, "EPO-2026-0002", APPROVE)
    with pytest.raises(ValueError, match="not at 'form_b_approval'"):
        await decide(rt, "EPO-2026-0002", APPROVE)
    with pytest.raises(ValueError, match="not at 'form_d_signature'"):
        await sign(rt, "EPO-2026-0002", SignatureDecision(decision="sign", by="judge-3"))
    with pytest.raises(ValueError, match="for case EPO-2026-0001"):
        await rectify(rt, "EPO-2026-0002", filing("EPO-2026-0001"))


async def test_each_model_run_is_recorded_with_its_usage(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0001"))
    (run, allocation) = rt.store.get("EPO-2026-0001")["model_runs"]
    assert (run["agent"], allocation["agent"]) == ("filing_completeness", "allocation")
    assert run["model"] == rt.model_id and run["seconds"] >= 0 and run["total_tokens"] is None
    checked = [e for e in rt.audit.events("EPO-2026-0001") if e["data"].get("to_state") == "Checked"]
    assert checked[0]["data"]["details"]["model_run"] == run


async def test_only_the_reviewing_role_closes_a_post_review_task(make_runtime, filing):
    rt = make_runtime(mode="post_review")
    await start_matter(rt, filing("EPO-2026-0002"))
    with pytest.raises(ValueError, match="Only a registrar"):
        record_review(rt, "EPO-2026-0002", 0, outcome="correct", by="clerk-2", role="clerk")
    task = record_review(rt, "EPO-2026-0002", 0, outcome="correct", by="registrar-7", role="registrar")
    assert task["status"] == "closed" and task["outcome"] == "correct"
    with pytest.raises(ValueError, match="no open review task"):
        record_review(rt, "EPO-2026-0002", 0, outcome="incorrect", by="registrar-7", role="registrar")
    reviewed = [e for e in rt.audit.events("EPO-2026-0002") if e["type"] == "gca.review.recorded"]
    assert reviewed[0]["data"]["decision"] == "correct" and not reviewed[0]["data"]["party_visible"]


async def test_a_judge_finds_a_referred_application_inadmissible_and_signs_the_rejection(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0004"))
    assert isinstance(run.waiting, AdmissibilityRequest) and run.waiting.codes == ["X01"]
    run = await decide_admissibility(rt, "EPO-2026-0004", AdmissibilityDecision(decision="inadmissible",
                                                                                by="judge-3"))
    assert run.state == "RejectionDrafted" and "Article 11(1)(a)" in run.waiting.draft
    run = await sign(rt, "EPO-2026-0004", SignatureDecision(decision="sign", by="judge-3"))
    assert run.state == "Rejected" and rt.audit.verify("EPO-2026-0004").ok


async def test_an_admissible_referral_goes_on_to_allocation(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0004"))
    run = await decide_admissibility(rt, "EPO-2026-0004", AdmissibilityDecision(decision="admissible",
                                                                                by="judge-3"))
    assert run.state == "AllocationProposed"


async def test_a_registrar_takes_over_a_matter_passed_to_an_official(make_runtime, filing):
    rt = make_runtime(mode="shadow")
    assert (await start_matter(rt, filing("EPO-2026-0002"))).state == "NeedsAttention"
    order = Takeover(case_id="EPO-2026-0002", outcome="form_b", codes=["D01", "D05"], by="clerk-2", role="clerk")
    assert (await take_over(rt, "EPO-2026-0002", order)).state == "NeedsAttention"
    redraft = Takeover(case_id="EPO-2026-0002", outcome="redraft", by="registrar-7")
    assert (await take_over(rt, "EPO-2026-0002", redraft)).state == "NeedsAttention", "nothing to redraft yet"

    run = await take_over(rt, "EPO-2026-0002", order.model_copy(update={"by": "registrar-7", "role": "registrar"}))
    assert run.state == "AwaitingRectification" and isinstance(run.waiting, RectificationRequest)
    (sent,) = [e for e in rt.audit.events("EPO-2026-0002") if e["type"] == "gca.notice.sent"]
    assert sent["data"]["actor"] == {"kind": "human", "id": "registrar-7", "role": "registrar"}
    assert [m["payload"]["codes"] for m in form_b_messages(rt, "EPO-2026-0002")] == [["D01", "D05"]]
