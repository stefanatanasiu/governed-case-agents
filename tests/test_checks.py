"""ADR-013 and WP-23: decision checks on the free text, and the per-case confidence that scales earned autonomy."""

import json

import pytest

from governed_case_agents.core.audit import party_view
from governed_case_agents.core.decisions import ScriptedDecisionClient
from governed_case_agents.scenarios.eu_payment_order import checks
from governed_case_agents.scenarios.eu_payment_order.agent import build_tools
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision, Takeover
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.scripted_model import decision_script
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, start_matter, take_over

APPROVE = GateDecision(decision="approve", by="registrar-7")


def answering(**fixed):
    """The offline decider with some answers fixed: a probability, or an exception the service raises."""
    def script(state, questions):
        answers = decision_script(state, questions)
        for name, value in fixed.items():
            if name in questions:
                if isinstance(value, Exception):
                    raise value
                answers[name] = {"type": "noul", "noul": value}
        return answers
    return ScriptedDecisionClient(script)


def runtime(tmp_path, *, mode=None, decider=None):
    return Runtime.create(tmp_path / "state", mode=mode, decider=decider)


def events(rt, case_id, kind):
    return [e for e in rt.audit.events(case_id) if e["type"] == f"gca.{kind}"]


def form_b(rt, case_id):
    return [m for m in rt.store.outbox(case_id) if m["kind"] == "form_b_notice"]


async def test_the_decision_check_proposes_d04_to_the_agent_and_the_registrar(tmp_path, filing):
    rt = runtime(tmp_path)
    run = await start_matter(rt, filing("EPO-2026-0005"))
    assert run.state == "Deficient" and run.gate.deficiency_codes == ["D04"]
    (check,) = rt.store.get("EPO-2026-0005")["decision_checks"]
    assert check["outcome"] == "answered" and check["proposed"] == ["D04"]
    assert check["question_version"] == rt.check_rules.version and set(check["codes"].values()) == {"D04", "D05"}
    checklist = next(t for t in build_tools(rt) if t.name == "run_checklist")
    output = json.loads(checklist("EPO-2026-0005"))
    assert output["findings"] == [] and [p["code"] for p in output["decision_proposals"]] == ["D04"]
    assert any(e["data"]["details"]["tool"] == "run_checklist" for e in events(rt, "EPO-2026-0005", "tool.call"))
    assert run.gate.confidence == pytest.approx(0.98 * 0.99)
    (made,) = [e for e in events(rt, "EPO-2026-0005", "decision.made")
               if e["data"]["details"].get("check") == checks.CHECK_ID]
    assert made["data"]["decision"] == "proposed" and "D04" in made["data"]["summary"]
    assert "decision.made" not in json.dumps(party_view(rt.audit.events("EPO-2026-0005")))


async def test_a_question_the_checklist_settled_is_not_asked(tmp_path, filing):
    rt = runtime(tmp_path)
    await start_matter(rt, filing("EPO-2026-0002"))
    (check,) = rt.store.get("EPO-2026-0002")["decision_checks"]
    assert check["settled_by_rules"] == ["D05"] and list(check["codes"].values()) == ["D04"]


async def test_post_review_acts_on_its_own_only_with_enough_confidence(tmp_path, filing):
    confident = runtime(tmp_path / "a", mode="post_review")
    run = await start_matter(confident, filing("EPO-2026-0003"))
    assert run.state == "AwaitingRectification" and len(form_b(confident, "EPO-2026-0003")) == 1
    (task,) = confident.store.get("EPO-2026-0003")["review_tasks"]
    assert task["confidence"] == pytest.approx(0.99 * 0.99)

    # The decision check proposes D05, and the agent does not keep it: the two disagree, so a person approves first.
    doubtful = runtime(tmp_path / "b", mode="post_review", decider=answering(evidence_described=0.03))
    run = await start_matter(doubtful, filing("EPO-2026-0003"))
    assert run.state == "Deficient" and form_b(doubtful, "EPO-2026-0003") == []
    assert run.gate.deficiency_codes == ["D03"] and run.gate.confidence == pytest.approx(0.03 * 0.99)
    record = doubtful.store.get("EPO-2026-0003")
    assert record["review_tasks"] == [] and record["confidence"]["notes"] == [
        "The decision check proposed D05, and the agent did not keep it."]
    (policy,) = [e for e in events(doubtful, "EPO-2026-0003", "policy.decision")
                 if e["data"]["details"]["tool"] == "send_form_b_notice"]
    assert policy["data"]["decision"] == "require_approval" and "confidence" in policy["data"]["summary"]
    assert policy["data"]["details"]["confidence"]["threshold"] == doubtful.check_rules.act
    run = await decide(doubtful, "EPO-2026-0003", APPROVE)
    assert run.state == "AwaitingRectification" and len(form_b(doubtful, "EPO-2026-0003")) == 1


async def test_without_a_decision_the_agent_never_acts_on_its_own(tmp_path, filing):
    rt = runtime(tmp_path, mode="post_review", decider=answering(cause_of_action=TimeoutError("no answer")))
    run = await start_matter(rt, filing("EPO-2026-0003"))
    assert run.state == "Deficient" and form_b(rt, "EPO-2026-0003") == [] and run.gate.confidence is None
    record = rt.store.get("EPO-2026-0003")
    assert record["decision_checks"][-1]["outcome"] == "unavailable" and record["confidence"]["value"] is None
    made = [e for e in events(rt, "EPO-2026-0003", "decision.made")
            if e["data"]["details"].get("check") == checks.CHECK_ID]
    assert made[0]["data"]["decision"] == "unavailable" and "a person approves first" in made[0]["data"]["summary"]


async def test_confidence_never_grants_what_the_policy_withholds(tmp_path, filing):
    rt = runtime(tmp_path)  # pre-approval: the confidence is shown to the registrar, and nothing more
    run = await start_matter(rt, filing("EPO-2026-0003"))
    assert run.state == "Deficient" and form_b(rt, "EPO-2026-0003") == [] and run.gate.confidence > rt.check_rules.act
    (policy,) = [e for e in events(rt, "EPO-2026-0003", "policy.decision")
                 if e["data"]["details"]["tool"] == "send_form_b_notice"]
    assert policy["data"]["decision"] == "require_approval" and "confidence" not in policy["data"]["details"]


async def test_a_doubtful_complete_result_goes_to_a_registrar_first(tmp_path, filing):
    rt = runtime(tmp_path, decider=answering(cause_of_action=0.1))
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "NeedsAttention" and "doubts it" in run.outcome.detail
    record = rt.store.get("EPO-2026-0001")
    assert record["completeness"]["status"] == "complete" and record["confidence"]["value"] == pytest.approx(0.1 * 0.99)
    assert not record.get("allocations")
    run = await take_over(rt, "EPO-2026-0001", Takeover(case_id="EPO-2026-0001", outcome="form_b", codes=["D04"],
                                                        by="registrar-7"))
    assert run.state == "AwaitingRectification" and len(form_b(rt, "EPO-2026-0001")) == 1


async def test_a_confident_complete_result_goes_on_to_allocation(tmp_path, filing):
    rt = runtime(tmp_path)
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "AllocationProposed"
    assert rt.store.get("EPO-2026-0001")["confidence"]["value"] == pytest.approx(0.99 * 0.99)


def test_the_confidence_is_the_probability_of_the_answers_the_agent_gave():
    check = {"outcome": "answered", "answers": {"cause_of_action": 0.1, "evidence_described": 0.8},
             "codes": {"cause_of_action": "D04", "evidence_described": "D05"}, "proposed": ["D04"]}
    assert checks.confidence(check, ["D04"]) == pytest.approx(0.9 * 0.8)
    assert checks.confidence(check, []) == pytest.approx(0.1 * 0.8)
    assert checks.confidence(check, ["D04", "D05"]) == pytest.approx(0.9 * 0.2)
    assert checks.confidence({**check, "outcome": "settled"}, []) == 1.0
    assert checks.confidence({**check, "outcome": "unavailable"}, ["D04"]) is None
    assert checks.confidence(None, []) is None
    assert checks.disagreements(check, ["D05"]) == [
        "The decision check proposed D04, and the agent did not keep it.",
        "The agent added D05, and the decision check found the requirement met (80.00% that it is)."]
