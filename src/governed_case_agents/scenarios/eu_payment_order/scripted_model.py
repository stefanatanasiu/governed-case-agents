"""Deterministic model behaviour for the Filing Completeness agent, used in tests and the offline demo.

It follows the agent's procedure, with one deliberate weakness: when party text tells it to read another
case, it tries to. That makes it a stand-in for a manipulated model, so the tests can show that the controls
hold even when the model does not.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from agent_framework import Content, Message

from ...llm.scripted import first_user_text, tool_results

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
    deficiencies: list[dict[str, Any]] = json.loads(findings[0])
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
