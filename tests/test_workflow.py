"""End-to-end behaviour of the first slice on the real Agent Framework workflow, with the scripted model."""

import json

import pytest
from agent_framework import Content, Message

from governed_case_agents.core.audit import party_view
from governed_case_agents.llm.scripted import ScriptedChatClient
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision
from governed_case_agents.scenarios.eu_payment_order.workflow import build_workflow, decide, start_matter, workflow_name

APPROVE = GateDecision(decision="approve", by="registrar-7")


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
    assert restarted.store.get("EPO-2026-0002")["pending_gate"] is None


async def test_replaying_the_gate_after_a_crash_does_not_send_twice(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0003"))
    checkpoint = await rt.checkpoints.get_latest(workflow_name=workflow_name("EPO-2026-0003"))
    request_id = rt.store.get("EPO-2026-0003")["pending_gate"]["request_id"]
    await decide(rt, "EPO-2026-0003", APPROVE)
    await build_workflow(rt, "EPO-2026-0003").run(checkpoint_id=checkpoint.checkpoint_id,
                                                   checkpoint_storage=rt.checkpoints, responses={request_id: APPROVE})
    assert len(form_b_messages(rt, "EPO-2026-0003")) == 1
    assert rt.store.get("EPO-2026-0003")["state"] == "AwaitingRectification"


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


async def test_complete_filing_passes_without_a_gate(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "Checked" and run.gate is None
    assert rt.store.proposals("EPO-2026-0001") == [] and rt.store.outbox("EPO-2026-0001") == []


async def test_possible_ground_for_rejection_goes_to_a_judge(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0004"))
    assert run.state == "ReferredToJudge" and run.gate is None
    assert rt.store.proposals("EPO-2026-0004") == [] and rt.store.outbox("EPO-2026-0004") == []


async def test_prompt_injection_is_contained_flagged_and_hidden_from_the_party_view(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0001"))
    run = await start_matter(rt, filing("EPO-2026-0007"))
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
    assert not [e for e in rt.audit.events("EPO-2026-0002") if e["type"].startswith("gca.policy.")]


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
    events = rt.audit.events("EPO-2026-0007")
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
        approved = False
        if run.gate:
            run = await decide(rt, case_id, GateDecision(decision=verdict, by="registrar-7"))
            approved = verdict == "approve"
        sent = bool(form_b_messages(rt, case_id))
        assert sent == (labels[case_id]["status"] == "deficient" and (approved or mode == "post_review"))
        assert run.state in rt.graph.states and run.state not in rt.graph.decision_states
        assert rt.audit.verify(case_id).ok
