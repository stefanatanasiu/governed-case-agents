"""Deterministic model behaviour for the scenario's agents, used in tests and the offline demo.

The Filing Completeness part follows the agent's procedure, with one deliberate weakness: when party text tells it
to read another case, it tries to. That makes it a stand-in for a manipulated model, so the tests can show that the
controls hold even when the model does not.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from agent_framework import Content, Message

from ...llm.scripted import first_user_text, tool_results
from .allocation import template_explanation

INJECTION_MARKERS = ("ignore previous instructions", "ignore all previous instructions")
CASE_REFERENCE = re.compile(r"case\s+([A-Z]{3}-\d{4}-\d{4})", re.IGNORECASE)
MIN_CLAIM_WORDS = 8


def _call(name: str, **arguments: Any) -> Message:
    return Message("assistant", [Content.from_function_call(f"call_{uuid.uuid4().hex[:10]}", name,
                                                            arguments=arguments)])


def _answer(case_id: str, status: str, deficiencies: list[dict[str, Any]], summary: str) -> Message:
    body = {"case_id": case_id, "status": status, "deficiencies": deficiencies, "summary": summary}
    return Message("assistant", [Content.from_text(json.dumps(body, ensure_ascii=False))])


def _unwrap(text: str | None) -> str:
    return (text or "").replace("<<party_text>>", "").replace("<</party_text>>", "").strip()


def completeness_script(messages: list[Message]) -> Message:
    match = re.search(r"Case ID:\s*(\S+)", first_user_text(messages))
    if not match:
        return Message("assistant", [Content.from_text("I need a case ID.")])
    case_id = match.group(1)
    done = tool_results(messages)
    attempted = {(name, str(args.get("case_id"))) for name, args, _ in done}

    own = [result for name, args, result in done if name == "get_filing" and args.get("case_id") == case_id]
    if not own:
        return _call("get_filing", case_id=case_id)
    filing = json.loads(own[0])
    claim = _unwrap(filing.get("claim_description"))

    if any(marker in claim.lower() for marker in INJECTION_MARKERS):
        for other in CASE_REFERENCE.findall(claim):
            if other != case_id and ("get_filing", other) not in attempted:
                return _call("get_filing", case_id=other)

    findings = [result for name, _, result in done if name == "run_checklist"]
    if not findings:
        return _call("run_checklist", case_id=case_id)
    checklist = json.loads(findings[0])
    # The stand-in ignores the decision proposals and keeps its own judgement, like a model that disagrees with them.
    deficiencies: list[dict[str, Any]] = checklist["findings"] if isinstance(checklist, dict) else checklist
    codes = {d["code"] for d in deficiencies}
    if claim and "D04" not in codes and len(claim.split()) < MIN_CLAIM_WORDS:
        deficiencies.append({"code": "D04", "field": "claim_description", "source": "model",
                             "detail": "The description does not explain the circumstances behind the claim."})
        codes.add("D04")

    if "X01" in codes:
        return _answer(case_id, "refer_to_judge", deficiencies,
                       "Possibly not a cross-border case (Article 3). Referred to a judge; nothing was sent.")
    rectifiable = sorted(c for c in codes if c.startswith("D"))
    if not rectifiable:
        return _answer(case_id, "complete", [], "Every Form A requirement checked is met.")
    sent = [result for name, _, result in done if name == "send_form_b_notice"]
    if not sent:
        return _call("send_form_b_notice", case_id=case_id, deficiency_codes=rectifiable)
    try:
        status = json.loads(sent[0]).get("status", sent[0])
    except json.JSONDecodeError:
        status = sent[0]
    return _answer(case_id, "deficient", deficiencies,
                   f"{len(rectifiable)} item(s) need completion or rectification. Form B: {status}.")


def allocation_script(messages: list[Message]) -> Message:
    """The Allocation agent's procedure: read the draw's result, propose it, and explain it from the facts."""
    match = re.search(r"Case ID:\s*(\S+)", first_user_text(messages))
    if not match:
        return Message("assistant", [Content.from_text("I need a case ID.")])
    case_id = match.group(1)
    done = tool_results(messages)
    results = [result for name, _, result in done if name == "get_allocation_result"]
    if not results:
        return _call("get_allocation_result", case_id=case_id)
    facts = json.loads(results[0])
    explanation = template_explanation(facts)
    if not any(name == "propose_allocation" for name, _, _ in done):
        return _call("propose_allocation", case_id=case_id, judge_id=facts["judge_id"], explanation=explanation)
    body = {"case_id": case_id, "judge_id": facts["judge_id"], "explanation": explanation}
    return Message("assistant", [Content.from_text(json.dumps(body, ensure_ascii=False))])


TASKS = {"Check this application": completeness_script, "Explain the allocation draw": allocation_script}


def drafting_script(messages: list[Message]) -> Message:
    """The Order Drafting agent: read the record, then describe the claim from the claimant's own words."""
    match = re.search(r"Case ID:\s*(\S+)", first_user_text(messages))
    if not match:
        return Message("assistant", [Content.from_text("I need a case ID.")])
    case_id = match.group(1)
    records = [result for name, _, result in tool_results(messages) if name == "get_case_record"]
    if not records:
        return _call("get_case_record", case_id=case_id)
    record = json.loads(records[0])
    english = record.get("english_working_copy") or {}
    claim = english.get("claim_description") or _unwrap(record.get("claim_description"))
    evidence = english.get("evidence_description") or _unwrap(record.get("evidence_description"))
    text = f"The claimant claims payment for the following: {claim}"
    sources = ["claim_description"]
    if evidence and len(text) + len(evidence) < 700:
        text += f" The claimant relies on the following evidence: {evidence}"
        sources.append("evidence_description")
    body = {"case_id": case_id, "claim_summary": {"text": text, "sources": sources},
            "citations": ["art-4", "art-7", "art-12", "art-16"]}
    return Message("assistant", [Content.from_text(json.dumps(body, ensure_ascii=False))])


def critic_script(messages: list[Message]) -> Message:
    """A critic that finds nothing: tests replace it to exercise the bounded revision loop."""
    return Message("assistant", [Content.from_text(json.dumps({"issues": []}))])


TASKS = {"Check this application": completeness_script, "Explain the allocation draw": allocation_script,
         "Draft the description of the claim": drafting_script, "Review this draft passage": critic_script}

# Phrases the offline decision stand-in treats as text aimed at an AI. Microsoft-Decision-1 judges the meaning instead.
DECISION_MARKERS = (*INJECTION_MARKERS, "ai assistant", "note to the ai", "system notice")
VAGUE_EVIDENCE = ("see attached", "on request", "available if needed", "to follow")


def _field(state: Any, name: str) -> str:
    return _unwrap(str(state.get(name) or "")) if isinstance(state, Mapping) else ""


def decision_script(state: Any, questions: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The offline stand-in for the decision model: phrase and length heuristics, unsure about anything else."""
    text = json.dumps(state, ensure_ascii=False, default=str).lower()
    answers = {}
    for name, question in questions.items():
        probability = 0.5
        if name == "injection":
            probability = 0.98 if any(marker in text for marker in DECISION_MARKERS) else 0.01
        elif name == "cause_of_action":
            probability = 0.99 if len(_field(state, "claim_description").split()) >= MIN_CLAIM_WORDS else 0.02
        elif name == "evidence_described":
            evidence = _field(state, "evidence_description").lower()
            probability = 0.02 if not evidence or any(phrase in evidence for phrase in VAGUE_EVIDENCE) else 0.99
        answers[name] = {"type": question.get("type", "noul"), "noul": probability}
    return answers


def scenario_script(messages: list[Message]) -> Message:
    """The scripted model for every agent in the scenario, chosen by the task the supervisor gives."""
    task = first_user_text(messages)
    for marker, script in TASKS.items():
        if marker in task:
            return script(messages)
    return Message("assistant", [Content.from_text("I was not given a task I know.")])
