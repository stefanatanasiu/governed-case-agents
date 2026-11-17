"""The oversight console for the first slice. It stands in for the court's case-management UI (ADR-011).

Pages: the queue, a case with the agent's findings and its steps as they happen, the registrar gate, the claimant's
reply and the court clock, the judge's signature, the audit trail, the parties' view, and a demonstration of tamper
detection on an in-memory copy. Officials act only through the gates the workflow exposes, so the console adds no
power the CLI lacks. Pages are rendered on the server and use plain forms. One small script, served by this app,
polls while an agent works. There is no third-party front-end code, so a strict Content Security Policy applies.

Demonstration identities stand in for sign-in: the person using the console picks who they act as.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, TypeVar
from urllib.parse import urlsplit

import yaml
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from pydantic import ValidationError

from .. import __version__
from ..core import telemetry
from ..core.audit import INTERNAL_TYPE_PREFIXES, party_view, sha256_of, verify_chain
from ..core.autonomy import TRAIL as GOVERNANCE_TRAIL
from ..core.clock import CourtClock
from ..core.draw import audit_draws, verify
from ..core.policy import Mode
from ..scenarios.eu_payment_order import operations
from ..scenarios.eu_payment_order.agent import AGENT_ID
from ..scenarios.eu_payment_order.allocation import judge_label
from ..scenarios.eu_payment_order.checks import summary as check_summary
from ..scenarios.eu_payment_order.drafting import WATERMARK
from ..scenarios.eu_payment_order.models import (
    AdjournmentDecision,
    AdmissibilityDecision,
    AllocationDecision,
    BookingDecision,
    Filing,
    GateDecision,
    OrderDecision,
    ScreeningDecision,
    SignatureDecision,
    SlotAnswerEntry,
    Takeover,
    apply_corrections,
)
from ..scenarios.eu_payment_order.rules import render_form_b, run_checklist
from ..scenarios.eu_payment_order.runtime import Runtime
from ..scenarios.eu_payment_order.screening import percent, tools_withheld
from ..scenarios.eu_payment_order.translation import AGENT_ID as TRANSLATION_ID
from ..scenarios.eu_payment_order.translation import LANGUAGE_NAMES, TRANSLATOR_ROLE
from ..scenarios.eu_payment_order.workflow import (
    ADJOURNMENT_GATE,
    ADMISSIBILITY,
    ALLOCATION_GATE,
    BOOKING_GATE,
    FORM_B_GATE,
    FORM_D_GATE,
    FORM_E_GATE,
    FORM_G_GATE,
    HEARING,
    OPPOSITION,
    RECTIFICATION,
    RESPONSES,
    SCREENING,
    SERVICE,
    answer_offer,
    approve_translation,
    decide,
    decide_admissibility,
    decide_allocation,
    decide_booking,
    due_time_limits,
    expire_time_limit,
    lodge_opposition,
    record_hearing,
    record_review,
    record_service,
    rectify,
    request_adjournment,
    review_screening,
    sign,
    sign_adjournment,
    sign_order,
    start_matter,
    take_over,
)
from .worker import Job, MatterWorker

log = logging.getLogger(__name__)
T = TypeVar("T")

HERE = Path(__file__).parent
CASE_ID = re.compile(r"[A-Z0-9][A-Z0-9-]{2,39}")
DECISION_TIMEOUT_SECONDS = 60
PERSONA_COOKIE = "gca_persona"
# The light or dark theme someone chose with the switch in the header; without it, the browser's preference applies.
THEME_COOKIE = "gca_theme"
THEMES = ("light", "dark")
# Demonstration identities, in place of sign-in. The clerk shows that only the approver role is accepted.
PERSONAS = {
    "registrar": {"id": "registrar-7", "role": "registrar", "label": "Registrar"},
    "president": {"id": "president-1", "role": "court_president", "label": "Court president"},
    "judge": {"id": "judge-3", "role": "judge", "label": "Judge"},
    "translator": {"id": "translator-4", "role": TRANSLATOR_ROLE, "label": "Court translator"},
    "clerk": {"id": "clerk-2", "role": "clerk", "label": "Clerk"},
    "board": {"id": "board-1", "role": "governance_board", "label": "Governance board"},
}

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}
MESSAGES = {
    "decided": ("ok", "Decision recorded. The matter resumed from its checkpoint."),
    "signed": ("ok", "Decision recorded. The matter resumed from its checkpoint."),
    "reviewed": ("ok", "Review recorded. It counts as evidence for the agent's autonomy level."),
    "replied": ("ok", "The claimant's reply was received. The agent is checking the application again."),
    "clock": ("ok", "The court clock moved forward. Time limits that passed have taken effect."),
    "busy": ("warn", "This case is already being processed. Wait for it to finish."),
    "not-waiting": ("warn", "This case is no longer waiting for that."),
    "choose": ("warn", "Tick at least one item to send, or reject the proposal."),
    "wrong-role": ("warn", "Only a registrar can close a post-review task. Switch to the registrar."),
    "ground": ("warn", "A rejection needs a ground from the list. Without one, the allocation stands."),
    "allocated": ("ok", "Decision recorded. The matter resumed from its checkpoint, and the agents are working on "
                        "the next step."),
    "unconfirmed": ("warn", "Confirm every critical field before signing, or decline to sign."),
    "served": ("ok", "Service recorded. The defendant's time limit for an opposition is running."),
    "opposed": ("ok", "The statement of opposition was lodged."),
    "taken-over": ("ok", "Recorded. The matter goes on from the outcome of your check."),
    "released": ("ok", "Released. The agents are reading the application now."),
    "handled": ("ok", "Recorded. The matter is passed to you: take it over below."),
    "registrar-only": ("warn", "Only a registrar can take over a matter. Switch to the registrar at the top."),
    "failed": ("alert", "The operation failed. The error is shown below."),
    "lodged-all": ("ok", "The seed filings were lodged. The agent checks two at a time."),
    "promoted": ("ok", "Promotion approved. A new policy version applies from the next run."),
    "declined": ("ok", "Promotion declined. The agent keeps its mode, and the evidence keeps counting."),
    "suspended": ("ok", "The agent is suspended. Its new matters go to people until it is reinstated."),
    "reinstated": ("ok", "The agent is reinstated, in the mode it had before the suspension."),
    "governance-only": ("warn", "Only the governance board decides on an agent's autonomy. Switch identity at the "
                                "top."),
    "stale": ("warn", "That proposal is no longer pending, or the agent's mode has changed since."),
    "booked": ("ok", "Decision recorded. The hearing is booked and both parties were notified, or new slots are "
                     "being offered."),
    "answered": ("ok", "Your answer was recorded. The court resolves the offer when every party has answered or the "
                       "time to answer ends."),
    "adjournment-requested": ("ok", "Your request was recorded. The court system drafted an order; only the judge "
                                    "decides."),
    "adjourned": ("ok", "Decision recorded. If the hearing was adjourned, both parties are offered new dates."),
    "held": ("ok", "Recorded: the hearing was held. The case goes on in ordinary proceedings."),
    "judge-only": ("warn", "Only the judge assigned to the case can do that. Switch to the judge at the top."),
    "translated": ("ok", "Approved. The translation was sent to the party; the original remains authoritative."),
    "certified": ("ok", "Certified. The evidence's translation now counts as reviewed by a court translator."),
    "translator-only": ("warn", "Only a court translator approves a translation. Switch to the court translator at "
                                "the top."),
    "empty-translation": ("warn", "Write the translation before approving it."),
    "choose-language": ("warn", "Choose the language the party is served in before approving the translation."),
}
MODE_TEXT = {
    Mode.SHADOW: "Shadow: the agent proposes, nothing is sent",
    Mode.PRE_APPROVAL: "Pre-approval: a registrar approves before anything is sent",
    Mode.POST_REVIEW: "Post-review: the agent sends, a registrar reviews afterwards",
    Mode.SUSPENDED: "Suspended: the agent is not used",
}
STATES = {
    "Received": ("Received", "muted"),
    "Translated": ("Translated", "info"),
    "Checked": ("Complete", "ok"),
    "Deficient": ("Deficient", "warn"),
    "AwaitingRectification": ("Awaiting rectification", "info"),
    "ReferredToJudge": ("Referred to a judge", "judge"),
    "RejectionDrafted": ("Rejection drafted", "judge"),
    "Rejected": ("Rejected", "final"),
    "AllocationProposed": ("Allocation proposed", "gate"),
    "Allocated": ("Allocated to a judge", "ok"),
    "OrderDrafted": ("Order drafted", "judge"),
    "Issued": ("Order issued", "info"),
    "Served": ("Served: opposition period", "info"),
    "Opposed": ("Opposed: scheduling a hearing", "warn"),
    "HearingScheduled": ("Hearing scheduled", "info"),
    "AdjournmentDrafted": ("Adjournment drafted", "judge"),
    "JudicialProceedings": ("Ordinary proceedings", "final"),
    "Enforceable": ("Enforceable", "final"),
    "NeedsAttention": ("Needs attention", "alert"),
}
WAITING = {
    FORM_B_GATE: ("Waiting for a registrar", "gate"),
    RECTIFICATION: ("Waiting for the claimant", "info"),
    FORM_D_GATE: ("Waiting for a judge", "judge"),
    ALLOCATION_GATE: ("Waiting for the court president", "gate"),
    FORM_E_GATE: ("Waiting for the judge", "judge"),
    SERVICE: ("Waiting for service", "info"),
    OPPOSITION: ("Opposition period", "info"),
    FORM_G_GATE: ("Waiting for a judge", "judge"),
    ADMISSIBILITY: ("Waiting for a judge", "judge"),
    SCREENING: ("Held by the injection gate", "alert"),
    RESPONSES: ("Waiting for a party's answer", "info"),
    BOOKING_GATE: ("Booking: waiting for a registrar", "gate"),
    HEARING: ("Hearing scheduled", "info"),
    ADJOURNMENT_GATE: ("Adjournment: waiting for the judge", "judge"),
}
GATE_LABELS = {FORM_B_GATE: "Form B approval (registrar)", ALLOCATION_GATE: "Allocation (court president)",
               FORM_E_GATE: "Order for payment, Form E (judge)", FORM_D_GATE: "Rejection, Form D (judge)",
               FORM_G_GATE: "Enforceability, Form G (judge)", ADMISSIBILITY: "Admissibility (judge)",
               SCREENING: "Held filing (registrar)", BOOKING_GATE: "Hearing booking (registrar)",
               ADJOURNMENT_GATE: "Adjournment (judge)"}
WORKING = {"run": "Agent working", "decision": "Applying the decision", "timer": "Applying the time limit",
           "review": "Recording the review", "drafting": "Agent drafting", "translation": "Recording the translation"}
PROGRESS = {
    "run": ("The agents are working",
            "The injection gate screens the application first, before any agent reads it. Then the Filing "
            "Completeness agent runs the Article 7 checklist and proposes what to send; a complete application goes "
            "on to the allocation draw, which the Allocation agent explains. The policy middleware checks every tool "
            "call."),
    "drafting": ("The Order Drafting agent is working",
                 "It writes only the description of the claim; the court system fills every other field and "
                 "calculates the interest. A deterministic verifier and a critic from another model family check the "
                 "draft, with at most two revisions."),
}
JUDGE_TASKS = {
    FORM_D_GATE: "A drafted rejection (Form D) waits for a judge's signature.",
    FORM_E_GATE: "The order for payment (Form E) waits for review and signature by {judge}.",
    FORM_G_GATE: "The declaration of enforceability (Form G) waits for a judge's signature.",
    ADMISSIBILITY: "A referred application waits for a judge's decision on admissibility.",
    ADJOURNMENT_GATE: "A request to adjourn the hearing waits for {judge}'s decision.",
}
NOTICE_TITLES = {"form_b_notice": "The request you received", "form_d_rejection": "The rejection you received",
                 "form_e_order": "The order for payment", "form_g_enforceability": "The declaration of enforceability",
                 "hearing_notice": "Notice of hearing", "adjournment_order": "Order adjourning the hearing"}
STATUS_TEXT = {
    "complete": "Complete: every requirement checked is met.",
    "deficient": "Deficient: the application needs completion or rectification.",
    "refer_to_judge": "Possibly inadmissible: referred to a judge.",
}
TOOL_TEXT = {
    "get_filing": "Read the application",
    "get_scheduling_state": "Read the hearing offer and the parties' answers",
    "book_hearing": "Booked the hearing in the slot the solver resolved",
    "run_checklist": "Ran the Article 7 checklist",
    "send_form_b_notice": "Sent the Form B request to the claimant",
    "get_allocation_result": "Read the result of the allocation draw",
    "propose_allocation": "Proposed the drawn judge to the court president",
    "get_case_record": "Read the case record for drafting",
    "translate_text": "Translated the claimant's free text into Lithuanian: a machine translation, as a working copy",
}
LANGUAGES = {"de": "German", "en": "English", "lt": "Lithuanian", "lv": "Latvian", "pl": "Polish"}
# The Form A fields a claimant can correct for each Form B item, with how the reply form asks for them.
REPLY_FIELDS = {
    "D01": [("claimant.name", "Claimant: name", "text"), ("claimant.address", "Claimant: address", "text"),
            ("claimant.country", "Claimant: country code", "text"), ("defendant.name", "Defendant: name", "text"),
            ("defendant.address", "Defendant: address", "text"),
            ("defendant.country", "Defendant: country code", "text")],
    "D02": [("principal_amount", "Principal amount", "text"), ("currency", "Currency", "text")],
    "D03": [("interest.rate_percent", "Interest rate (%)", "text"), ("interest.basis", "Legal basis of the interest",
                                                                      "text"),
            ("interest.from_date", "Interest runs from", "date")],
    "D04": [("claim_description", "Cause of action: the circumstances of the claim", "textarea")],
    "D05": [("evidence_description", "Evidence supporting the claim", "textarea")],
    "D06": [("jurisdiction_ground", "Ground of jurisdiction", "text")],
    "D07": [("declaration_signed", "I declare that the information provided is true", "checkbox"),
            ("signed_on", "Date of signature", "date")],
}
PRICES = operations.Prices.from_env()
PRICE_PER_MILLION = PRICES.generative_per_million_tokens
# Microsoft-Decision-1 costs far less than a generative model: USD 0.042 per million tokens (ADR-013).
DECISION_PRICE_PER_MILLION = PRICES.decision_per_million_tokens
# Spans the trace view hides unless asked: Agent Framework's message routing between the workflow's nodes.
TRACE_NOISE = ("edge_group.process", "message.send", "workflow.build")
SPAN_DETAILS = (("gen_ai.request.model", "{}"), ("gca.decision.model", "{}"), ("gca.decision.outcome", "{}"),
                ("gca.decision.proposed", "proposed {}"), ("gen_ai.usage.input_tokens", "{} tokens in"),
                ("gen_ai.usage.output_tokens", "{} out"), ("gca.role", "{}"), ("gca.model", "{}"))


def _read(read: Callable[[], T]) -> T:
    """Read local state, retrying briefly while another thread rewrites a file. Files stand in for a database."""
    for _ in range(10):
        try:
            return read()
        except json.JSONDecodeError:
            time.sleep(0.03)
    return read()


def _clock(value: str | datetime | None) -> str:
    if not value:
        return ""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    return moment.astimezone().strftime("%H:%M:%S")


def _date(value: str | datetime | None) -> str:
    """A court date, for deadlines and step times: 2 Dec 2026."""
    if not value:
        return ""
    moment = (datetime.fromisoformat(value) if isinstance(value, str) else value).astimezone()
    return f"{moment.day} {moment:%b %Y}"


def _duration(value: timedelta | None) -> str:
    if value is None:
        return ""
    seconds = value.total_seconds()
    if seconds < 60:
        return f"{seconds:.1f} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min {int(seconds % 60):02d} s"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h {int(seconds % 3600 // 60):02d} min"
    return f"{int(seconds // 86400)} days {int(seconds % 86400 // 3600)} h"


def _document(text: str | None) -> Markup:
    """A court document's text, escaped, for a <pre>: the template's title line and the reference paragraph under
    it set as headings, and the draft watermark as a stamp. Only the start of the text can be a title, so nothing a
    party wrote is ever set as one."""
    lines = (text or "").split("\n")
    title = lines[0].startswith("# ")
    reference = (title and len(lines) > 2 and not lines[1].strip() and bool(lines[2].strip())
                 and (len(lines) == 3 or not lines[3].strip()))
    marked: list[Markup] = []
    for index, line in enumerate(lines):
        if index == 0 and title:
            marked.append(Markup('<span class="doc-title">{}</span>').format(line[2:]))
        elif index == 2 and reference:
            marked.append(Markup('<span class="doc-ref">{}</span>').format(line))
        elif line == WATERMARK:
            marked.append(Markup('<span class="doc-stamp">{}</span>').format(line))
        else:
            marked.append(escape(line))
    return Markup("\n").join(marked)


def _party(document: dict[str, Any], role: str) -> str:
    party = document.get(role) or {}
    name = party.get("name") or f"{role.title()} name missing"
    return f"{name} ({party['country']})" if party.get("country") else name


def _amount(document: dict[str, Any]) -> str:
    value, currency = document.get("principal_amount"), document.get("currency")
    if value in (None, ""):
        return "No amount"
    try:
        text = f"{Decimal(str(value)):,.2f}"
    except InvalidOperation:
        text = str(value)
    return f"{currency} {text}" if currency else f"{text} (no currency)"


def _codes(record: dict[str, Any], proposal_id: str | None) -> list[str]:
    for proposal in record.get("proposals", []):
        if proposal["proposal_id"] == proposal_id:
            return sorted(proposal["arguments"].get("deficiency_codes") or [])
    return []


def _state_badge(record: dict[str, Any], job: Job | None) -> tuple[str, str]:
    if job is not None and job.running:
        return WORKING.get(job.kind, "Working"), "busy"
    pending = record.get("pending_gate") or {}
    if pending.get("gate") in WAITING:
        return WAITING[pending["gate"]]
    return STATES.get(record["state"], (record["state"], "muted"))


def _attention_reason(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        data = event["data"]
        if event["type"] == "gca.transition" and data.get("to_state") == "NeedsAttention":
            reason = data["summary"].removeprefix("Passed to a court official: ").rstrip(".")
            return reason[:1].upper() + reason[1:]
    return None


def _steps(events: list[dict[str, Any]], record: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The audit trail in plain language, without the policy decisions that precede each tool call."""
    steps = []
    for event in events:
        kind, data = event["type"].removeprefix("gca."), event["data"]
        details = data.get("details") or {}
        tool = details.get("tool", "")
        if kind == "tool.call":
            text, tone = TOOL_TEXT.get(tool, f"Called {tool}"), "done"
        elif kind == "proposal.recorded" and tool == "propose_allocation":
            text, tone = "Proposed the drawn judge to the court president, with an explanation", "held"
        elif kind == "proposal.recorded":
            codes = ", ".join(_codes(record or {}, details.get("proposal_id")))
            held = ("held for a registrar's approval" if data.get("decision") == "require_approval"
                    else "recorded for comparison only, not sent")
            text, tone = f"Proposed a Form B request ({codes}): {held}", "held"
        elif kind == "security.denied":
            text, tone = f"Blocked an out-of-policy call to {tool}: {details.get('reason')}", "blocked"
        elif kind == "review.recorded":
            text, tone = data["summary"], "human"
        elif kind == "allocation.drawn":
            text, tone = data["summary"], "sent"
        elif kind == "decision.made":
            if data.get("decision") in ("uncertain", "likely"):
                continue  # the hold that follows says the same, with what it means
            text = data["summary"]
            tone = {"clear": "done", "skipped": "done", "met": "done", "unavailable": "alert"}.get(
                data.get("decision"), "held")
        elif kind == "security.held":
            text, tone = data["summary"], "blocked"
        elif kind == "draft.reviewed":
            issues = details.get("issues") or []
            text = data["summary"] + (f" {issues[0]}" if issues else "")
            tone = "held" if issues else "done"
        elif kind in ("draft.created", "draft.edited"):
            text, tone = data["summary"], "human" if kind == "draft.edited" else "done"
        elif kind in ("agent.unavailable", "translation.withheld"):
            text, tone = data["summary"], "alert"
        elif kind.startswith("translation."):
            text = data["summary"]
            tone = {"translation.requested": "held", "translation.sent": "sent", "translation.certified": "human"}.get(
                kind, "alert" if details.get("blocked") else "done")
        elif kind in ("transition", "gate.requested", "gate.decided", "notice.sent"):
            text = data["summary"]
            tone = {"gate.requested": "held", "gate.decided": "human", "notice.sent": "sent"}.get(kind, "done")
            if data.get("to_state") == "NeedsAttention":
                tone = "alert"
            elif data.get("to_state") in ("Rejected", "Received") and data.get("from_state"):
                tone = "human" if data["to_state"] == "Rejected" else "sent"
        else:
            continue
        steps.append({"time": event["time"], "text": text, "tone": tone, "day": _date(event["time"])})
    if len({step["day"] for step in steps}) > 1:
        for index, step in enumerate(steps):
            step["new_day"] = index == 0 or step["day"] != steps[index - 1]["day"]
    return steps


def _timings(events: list[dict[str, Any]], record: dict[str, Any]) -> dict[str, Any] | None:
    """The agent's working time, how long each human gate waited, and court time since lodging."""
    if not events:
        return None
    runs = record.get("model_runs", [])
    waits, opened = [], {}
    for event in events:
        details = event["data"].get("details") or {}
        if event["type"] == "gca.gate.requested":
            opened[details.get("gate")] = datetime.fromisoformat(event["time"])
        elif event["type"] == "gca.gate.decided" and details.get("gate") in opened:
            started = opened.pop(details["gate"])
            waits.append({"role": (event["data"]["actor"].get("role") or "official").replace("_", " "),
                          "after": datetime.fromisoformat(event["time"]) - started})
    return {"agent": timedelta(seconds=sum(run["seconds"] for run in runs)), "runs": len(runs), "waits": waits,
            "elapsed": datetime.fromisoformat(events[-1]["time"]) - datetime.fromisoformat(events[0]["time"]),
            "pending_since": next(iter(opened.values()), None)}


def _span_detail(span: dict[str, Any]) -> str:
    attributes = span.get("attributes") or {}
    parts = [template.format(", ".join(map(str, value)) if isinstance(value, list) else value)
             for key, template in SPAN_DETAILS if (value := attributes.get(key)) not in (None, "", [])]
    if "gca.court_wait_seconds" in attributes:
        parts.append(f"{_duration(timedelta(seconds=attributes['gca.court_wait_seconds']))} in court time")
    return " · ".join(dict.fromkeys(parts))


def _walk(span: dict[str, Any], depth: int, children: dict[str, list[dict[str, Any]]], everything: bool,
          rows: list[tuple[dict[str, Any], int]]) -> None:
    shown = everything or not span["name"].startswith(TRACE_NOISE)
    if shown:
        rows.append((span, depth))
    for child in children.get(span["span_id"], []):
        _walk(child, depth + 1 if shown else depth, children, everything, rows)


def _trace_view(spans: list[dict[str, Any]], everything: bool = False) -> list[dict[str, Any]]:
    """A case's spans grouped by run or wait, each laid out as a waterfall scaled to its own length."""
    ids = {span["span_id"] for span in spans}
    children: dict[str, list[dict[str, Any]]] = {}
    roots = []
    for span in spans:
        if span["parent_id"] in ids:
            children.setdefault(span["parent_id"], []).append(span)
        else:
            roots.append(span)
    groups = []
    for root in roots:
        rows: list[tuple[dict[str, Any], int]] = []
        _walk(root, 0, children, everything, rows)
        start, end = root["start"], max(span["end"] for span, _ in rows)
        total = max(end - start, 1)
        groups.append({
            "title": root["name"], "at": datetime.fromtimestamp(start / 1e9, UTC), "seconds": total / 1e9,
            "rows": [{"name": span["name"], "depth": depth, "detail": _span_detail(span),
                      "x": round((span["start"] - start) / total * 1000, 1),
                      "width": max(round((span["end"] - span["start"]) / total * 1000, 1), 2),
                      "seconds": (span["end"] - span["start"]) / 1e9, "error": span.get("status") == "ERROR",
                      "kind": span["name"].split(" ", 1)[0]}
                     for span, depth in rows]})
    return groups


REASON_TEXT = {"other_hearing": "another hearing", "client_unavailable": "client unavailable", "travel": "travel",
               "illness": "illness", "other": "other reason"}
HEARING_STATES = ("Opposed", "HearingScheduled", "AdjournmentDrafted", "JudicialProceedings")


def _slot_text(slot_id: str | None) -> str:
    """A slot ID such as 2026-11-26T11:00/205/int-pl-1, in words."""
    if not slot_id:
        return ""
    start, room, *interpreters = slot_id.split("/")
    on, _, at = start.partition("T")
    return f"{_date(on)} at {at}, courtroom {room}" + (", with an interpreter" if interpreters else "")


def _answer_text(answer: Mapping[str, Any] | None) -> tuple[str, str]:
    if answer is None:
        return "no answer", "muted"
    if answer.get("available"):
        return "available" + (f", rank {answer['rank']}" if answer.get("rank") else ""), "ok"
    return f"declined: {REASON_TEXT.get(answer.get('reason') or 'other', answer.get('reason'))}", "warn"


def _hearing_view(record: dict[str, Any], pending: dict[str, Any], max_rounds: int) -> dict[str, Any] | None:
    """The hearing negotiation as the registrar sees it: each round's identical offer, every answer, the outcome."""
    rounds = record.get("hearing_rounds") or []
    if not rounds and record["state"] not in HEARING_STATES:
        return None
    shown = []
    for entry in rounds:
        slots = entry["offer"]["slots"]
        parties = []
        for party, answer in sorted(entry["parties"].items()):
            checked = answer.get("screening") or {}
            parties.append({
                "party": party, "agent": answer.get("channel") == "agent",
                "via": answer.get("firm_name") or "the parties' portal", "card": (answer.get("agent_card") or {}),
                "cells": [_answer_text((answer.get("answers") or {}).get(slot["slot_id"])
                                       if answer.get("answers") is not None else None) for slot in slots],
                "message": answer.get("message"), "flagged": checked.get("flagged"), "error": answer.get("error"),
                "score": percent(checked.get("probability")) if checked.get("probability") is not None else None})
        resolution = entry.get("resolution") or {}
        shown.append({"attempt": entry["attempt"], "round": entry["round"], "respond_by": entry["offer"]["respond_by"],
                      "slots": [{**slot, "text": _slot_text(slot["slot_id"]),
                                 "chosen": slot["slot_id"] == resolution.get("slot_id")} for slot in slots],
                      "parties": parties, "resolved": resolution.get("slot_id"), "why": resolution.get("explanation"),
                      "explanation": entry.get("explanation")})
    hearing = record.get("hearing")
    adjournment = None
    if pending.get("gate") == ADJOURNMENT_GATE:
        draft = next((d for d in record.get("drafts", []) if d["draft_id"] == pending.get("draft_id")), {})
        adjournment = {"text": draft.get("text"), "party": draft.get("requested_by"), "reason": draft.get("reason"),
                       "judge": judge_label(pending.get("judge_id") or "the assigned judge")}
    return {
        "rounds": shown, "max_rounds": max_rounds, "adjourned": record.get("adjourned", []),
        "booking": {"slot": _slot_text(pending["slot_id"]), "slot_id": pending["slot_id"], "role": pending["role"],
                    "exception": pending.get("exception"), "explanation": pending.get("explanation")}
        if pending.get("gate") == BOOKING_GATE else None,
        "hearing": {**hearing, "text": _slot_text(hearing["slot_id"])} if hearing else None,
        "adjournment": adjournment, "hearing_open": pending.get("gate") == HEARING,
        "waiting_for": pending.get("waiting_for") if pending.get("gate") == RESPONSES else None,
        "deadline": pending.get("deadline") if pending.get("gate") == RESPONSES else None,
        "held": record["state"] == "JudicialProceedings"}


def _least_certain_first(case: dict[str, Any]) -> float:
    """Queue order for reviews and approvals (ADR-013): the lowest per-case confidence first, unknown before all."""
    value = case.get("confidence")
    return -1.0 if value is None else value


def _decision_usage(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Calibrated decisions (injection gate, completeness checks): how many, how long, and their tokens, priced."""
    made = [entry for entry in entries if entry.get("outcome") not in ("skipped", "settled")]
    tokens = sum((entry.get("input_tokens") or 0) + (entry.get("output_tokens") or 0) for entry in made)
    return {"calls": len(made), "tokens": tokens, "seconds": sum(entry.get("seconds") or 0 for entry in made),
            "measured": any(entry.get("input_tokens") is not None for entry in made),
            "cost": tokens / 1_000_000 * DECISION_PRICE_PER_MILLION, "price": DECISION_PRICE_PER_MILLION}


def _usage(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Tokens from live model runs, priced at an assumed rate. The scripted model uses none."""
    measured = [run for run in runs if run.get("total_tokens") is not None]
    tokens = sum(run["total_tokens"] for run in measured)
    return {"runs": len(runs), "measured": len(measured), "tokens": tokens,
            "input": sum(run.get("input_tokens") or 0 for run in measured),
            "output": sum(run.get("output_tokens") or 0 for run in measured),
            "seconds": sum(run["seconds"] for run in runs),
            "cost": tokens / 1_000_000 * PRICE_PER_MILLION, "price": PRICE_PER_MILLION}


def _audit_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for number, event in enumerate(events, start=1):
        data, kind = event["data"], event["type"]
        actor = data["actor"]
        who = f"{actor['kind']}: {actor['id']}" + (f" ({actor['role']})" if actor["kind"] == "human" else "")
        internal = kind.startswith(INTERNAL_TYPE_PREFIXES)
        rows.append({
            "n": number, "time": event["time"], "type": kind.removeprefix("gca."), "actor": who,
            "cls": data.get("action_class") or "", "decision": data.get("decision") or "", "summary": data["summary"],
            "visible": bool(data.get("party_visible")) and not internal,
            "tone": "security" if kind.startswith("gca.security.") else "internal" if internal else "",
        })
    return rows


def _form_rows(document: dict[str, Any], findings: list[dict[str, Any]],
               translation: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    flagged = {part.strip() for finding in findings for part in str(finding.get("field") or "").split(",")}
    interest = document.get("interest") or {}
    if interest.get("demanded"):
        parts = [f"{interest['rate_percent']} %" if interest.get("rate_percent") else None, interest.get("basis"),
                 f"from {interest['from_date']}" if interest.get("from_date") else None]
        interest_text = ", ".join(p for p in parts if p) or "Claimed, with no rate, basis or start date"
    else:
        interest_text = "Not claimed"
    if not document.get("declaration_signed"):
        declaration = "Not signed"
    else:
        declaration = f"Signed on {document['signed_on']}" if document.get("signed_on") else "Signed, not dated"
    amount = None if document.get("principal_amount") in (None, "") else _amount(document)
    language = document.get("language") or ""
    rows: list[tuple[set[str], str, Any, bool]] = [
        (set(), "Court", document.get("court"), False),
        (set(), "Language of the application", f"{LANGUAGES.get(language, language)} ({language})", False),
    ]
    for role in ("claimant", "defendant"):
        party = document.get(role) or {}
        rows += [({f"{role}.name"}, f"{role.title()}: name", party.get("name"), False),
                 ({f"{role}.address"}, f"{role.title()}: address", party.get("address"), False),
                 ({f"{role}.country"}, f"{role.title()}: country", party.get("country"), False)]
    rows += [
        ({"jurisdiction_ground"}, "Ground of jurisdiction", document.get("jurisdiction_ground"), False),
        ({"principal_amount", "currency"}, "Principal amount", amount, False),
        ({"interest"}, "Interest", interest_text, False),
        ({"claim_description"}, "Cause of action, as written by the claimant", document.get("claim_description"),
         True),
        ({"evidence_description"}, "Evidence, as written by the claimant", document.get("evidence_description"),
         True),
        ({"declaration"}, "Declaration", declaration, False),
    ]

    def is_flagged(keys: set[str]) -> bool:
        return any(key == field or key.startswith(f"{field}.") for key in keys for field in flagged if field)

    copies = (translation or {}).get("fields", {})
    return [{"label": label, "value": value, "party": party, "flagged": is_flagged(keys),
             "working_copy": copies.get(next(iter(keys), "")) if party else None}
            for keys, label, value, party in rows]


def _translation_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """A translation task as the court translator's card shows it (ADR-006). Where the court could not tell the
    party's language, the card offers the EU's official languages to choose from."""
    language = LANGUAGE_NAMES.get(task["language"], task["language"]) if task.get("language") else None
    source = task.get("source") or ""
    if task["tier"] == 2:
        title = (f"{task['document'][:1].upper()}{task['document'][1:]} for the {task['party']}, into "
                 f"{language or 'the language of the place of service'}")
    else:
        title = f"Evidence description, into {language}"
    if task.get("status") != "approved":
        how = ""
    elif task.get("draft") is None:
        how = "translated by the court translator"
    else:
        how = "the machine draft, edited by the court translator" if task.get("edited") else \
            "the machine draft, approved as it was"
    return {**task, "title": title, "language_name": language, "source_name": LANGUAGE_NAMES.get(source, source),
            "passed": sum(1 for check in task.get("checks", []) if check["ok"]), "how": how,
            "choices": None if task.get("language") else sorted(LANGUAGE_NAMES.items(), key=lambda item: item[1])}


def _notice(message: Mapping[str, Any]) -> dict[str, Any]:
    """A document as the parties' view shows it: a translation is labelled, and points to its original."""
    payload = message["payload"]
    if message["kind"] != "translation":
        return {"kind": message["kind"], "title": NOTICE_TITLES.get(message["kind"], "A document from the court"),
                "text": payload["text"]}
    language = LANGUAGE_NAMES.get(payload.get("language", ""), payload.get("language", ""))
    title = NOTICE_TITLES.get(payload.get("of_kind", ""), "A document from the court")
    return {"kind": "translation", "title": f"{title}: translation into {language}", "text": payload["text"],
            "language": payload.get("language"),
            "note": f"Translated for the {payload.get('to', 'party')} and approved by a court translator. The original "
                    "is authoritative."}


def _job_view(job: Job | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {"kind": job.kind, "running": job.running, "error": job.error, "started_ms": int(job.started * 1000),
            "elapsed": int((job.finished or time.time()) - job.started)}


def _same_origin(request: Request) -> bool:
    """Refuse form posts from other sites. Requests without Origin or Referer come from local tools, not pages."""
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return True
    return urlsplit(source).netloc == request.headers.get("host")


def signed_in(request: Request) -> str | None:
    """The person signed in with Microsoft Entra ID, when Container Apps authentication fronts the console.

    The platform sets this header after sign-in and overwrites any value a client sends, so it is trusted only when
    GCA_SIGN_IN says the console runs behind it. Locally there is no sign-in: "Acting as" stands in for it.
    """
    if os.environ.get("GCA_SIGN_IN") != "easyauth":
        return None
    return request.headers.get("x-ms-client-principal-name") or None


def _parse_mode(value: str) -> str | None:
    if not value:
        return None
    try:
        return Mode(value).value
    except ValueError as exc:
        raise HTTPException(400, "Unknown autonomy mode") from exc


def _parse_model(value: str) -> bool:
    """True when the run should use the scripted stand-in rather than the console's model."""
    if value not in ("", "scripted"):
        raise HTTPException(400, "Unknown model choice")
    return value == "scripted"


def _agent_model(events: list[dict[str, Any]]) -> str | None:
    """The language model a case's agents ran on. The Translation agent's events name its machine-translation engine
    instead, which is the same whichever model a run uses."""
    return next((event["data"]["versions"].get("model") for event in events
                 if event["data"]["actor"]["kind"] == "agent" and event["data"]["actor"].get("id") != TRANSLATION_ID),
                None)


def _check_case_id(case_id: str) -> None:
    if not CASE_ID.fullmatch(case_id):
        raise HTTPException(404, "Unknown case")


def create_app(state_dir: Path, *, provider: str = "scripted", pack_dir: Path | None = None,
               client: Any = None, decider: Any = None, traces: Path | None = None) -> FastAPI:
    """Build the console. Matters run with `provider` ("scripted", "azure_openai" or "foundry").

    `decider` overrides the injection gate's decision model, which otherwise follows the provider.
    `traces` is the spans file that telemetry.configure() writes; without it, the trace view says tracing is off.
    """
    worker = MatterWorker(state_dir, provider=provider, pack_dir=pack_dir, client=client, decider=decider)
    reader = Runtime.create(worker.state_dir, pack_dir=pack_dir)  # reads only; never calls a model
    manifest = yaml.safe_load((reader.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))
    seed_dir = reader.pack_dir / manifest["data"]["filings"]
    seeds = {path.stem: Filing.model_validate_json(path.read_text(encoding="utf-8"))
             for path in sorted(seed_dir.glob("*.json"))}
    labels = json.loads((reader.pack_dir / manifest["data"]["labels"]).read_text(encoding="utf-8"))

    def mode_choices() -> list[tuple[str, str]]:
        """The lodge form's modes: the governed one first, as earned autonomy currently sets it."""
        governed = reader.governance.mode(AGENT_ID)
        return [("", f"As governed now. {MODE_TEXT[governed]}")] + [
            (mode.value, text) for mode, text in MODE_TEXT.items() if mode is not governed]

    models = [("", f"{worker.model_id.split(':', 1)[-1]}, the console's live model"),
              ("scripted", "Scripted stand-in for a manipulated model: it follows injected instructions")]
    models = models if worker.live else []
    lodge_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        worker.warm_up()
        yield
        worker.close()

    app = FastAPI(title="Governed Case Agents console", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.worker = worker
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters.update(clock=_clock, date=_date, duration=_duration, document=_document,
                                 seconds=lambda value: "–" if value is None else _duration(timedelta(seconds=value)))
    court_clock = CourtClock(worker.state_dir / "clock.json")
    progress_from: dict[str, int] = {}  # audit events already shown before the current run of each case

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if request.method == "POST" and not _same_origin(request):
            return PlainTextResponse("Refused: the request did not come from this console.", status_code=403)
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static/"):
            # Pages hold case data and are never stored. The fonts never change under their versioned URLs; the
            # stylesheet and script are checked against their ETag on each use, so a new release shows at once.
            immutable = path.startswith("/static/fonts/") and response.status_code == 200
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    def model_badge() -> dict[str, str]:
        status = worker.model_status
        if not worker.live:
            return {"state": "offline", "label": "Scripted model · offline",
                    "title": "A deterministic stand-in that deliberately follows injected instructions"}
        name = worker.model_id.split(":", 1)[-1]
        text = {"checking": "checking…", "ready": "ready", "unavailable": "unavailable"}.get(status.state, "")
        return {"state": status.state, "label": f"{name} · {text}", "title": f"{worker.model_id} {status.detail}"}

    def acting_as(request: Request) -> dict[str, str]:
        return PERSONAS.get(request.cookies.get(PERSONA_COOKIE, ""), PERSONAS["registrar"])

    def signer(request: Request, record: dict[str, Any] | None) -> dict[str, str]:
        """Who signs as the judge persona: the judge assigned to the case, or the duty judge before allocation."""
        who = acting_as(request)
        if who["role"] == "judge" and record and record.get("judge"):
            return {**who, "id": record["judge"]}
        return who

    def page(request: Request, name: str, context: dict[str, Any], status_code: int = 200) -> Response:
        offset = court_clock.offset
        common = {
            "scenario_name": manifest.get("name", ""), "model_badge": model_badge(), "model_id": worker.model_id,
            "decider_id": worker.shared_decider().name,
            "versions": reader.versions(), "app_version": __version__, "state_dir": str(worker.state_dir),
            "message": MESSAGES.get(request.query_params.get("msg", "")),
            "rectification_days": reader.rules.rectification_days, "persona": acting_as(request),
            "personas": PERSONAS, "court_date": court_clock.now(),
            "court_days_ahead": round(offset / timedelta(days=1)) if offset else 0,
            "here": request.url.path, "signed_in": signed_in(request),
            "theme": request.cookies.get(THEME_COOKIE) if request.cookies.get(THEME_COOKIE) in THEMES else None,
            "translator_role": TRANSLATOR_ROLE,
        }
        return templates.TemplateResponse(request, name, {**common, **context}, status_code=status_code)

    def resume(case_id: str, kind: str, work: Callable[[Runtime], Any], *, wait: bool = True) -> Job | None:
        """Act on a case through the worker, with the model its run used, so its audit versions stay truthful.

        Before any agent has run (a filing the injection gate held), the model is the one it was lodged with.
        """
        events = _read(lambda: reader.audit.events(case_id))
        model = _agent_model(events) or (events[0]["data"]["versions"].get("model") if events else None)
        scripted = model == worker.scripted_model_id
        job = worker.submit(case_id, kind, work, scripted=scripted)
        if job is not None and wait and job.future is not None:
            job.future.result(timeout=DECISION_TIMEOUT_SECONDS)
        return job

    def fire_due_time_limits() -> None:
        """Let every rectification time limit that has passed on the court clock take effect."""
        for case_id in due_time_limits(reader):
            resume(case_id, "timer", lambda rt, case_id=case_id: expire_time_limit(rt, case_id))

    def taken(case_id: str) -> bool:
        job = worker.job(case_id)
        return reader.store.exists(case_id) or (job is not None and job.running)

    def next_free(base: str) -> str:
        candidate, number = base, 1
        while taken(candidate):
            number += 1
            candidate = f"{base}-{number}"
        return candidate

    def start(filing: Filing, mode: str | None, scripted: bool = False) -> None:
        async def work(rt: Runtime) -> None:
            run = await start_matter(rt, filing)
            log.info("%s is now %s", run.case_id, run.state)

        if worker.submit(filing.filing_id, "run", work, mode=mode, scripted=scripted) is None:
            raise HTTPException(409, "This case is already being processed")
        model = worker.scripted_model_id if scripted or not worker.live else worker.model_id
        log.info("Lodged %s (mode: %s, model: %s)", filing.filing_id, mode or "as set in policy.yaml", model)

    def summary(case_id: str) -> dict[str, Any]:
        record = _read(lambda: reader.store.get(case_id))
        events = _read(lambda: reader.audit.events(case_id))
        job = worker.job(case_id)
        label, badge = _state_badge(record, job)
        pending = record.get("pending_gate") or {}
        idle = not (job and job.running)
        document = record["document"]
        return {
            "case_id": case_id, "state": record["state"], "label": label, "badge": badge,
            "claimant": _party(document, "claimant"), "defendant": _party(document, "defendant"),
            "amount": _amount(document), "received": events[0]["time"] if events else "",
            "waiting": idle and pending.get("gate") == FORM_B_GATE,
            "claimant_due": pending.get("deadline") if idle and pending.get("gate") == RECTIFICATION else None,
            "defendant_due": pending.get("deadline") if idle and pending.get("gate") == OPPOSITION else None,
            "service_due": idle and pending.get("gate") == SERVICE,
            "judge_due": idle and pending.get("gate") in JUDGE_TASKS,
            "judge_task": JUDGE_TASKS.get(pending.get("gate"), "").format(
                judge=judge_label(record.get("judge") or "the assigned judge")),
            "president_due": idle and pending.get("gate") == ALLOCATION_GATE,
            "screening_due": idle and pending.get("gate") == SCREENING,
            "booking_due": idle and pending.get("gate") == BOOKING_GATE,
            "booking_slot": _slot_text(pending.get("slot_id")) if pending.get("gate") == BOOKING_GATE else "",
            "held_score": percent(pending.get("probability")) if pending.get("gate") == SCREENING else "",
            "screenings": record.get("screenings", []),
            "decision_checks": record.get("decision_checks", []),
            "confidence": (record.get("confidence") or {}).get("value"),
            "confidence_text": percent((record.get("confidence") or {}).get("value"))
                               if (record.get("confidence") or {}).get("value") is not None else "unknown",
            "proposed_judge": judge_label(pending["judge_id"]) if pending.get("judge_id") else None,
            "proposed": _codes(record, pending.get("proposal_id")),
            "blocked": sum(event["type"] == "gca.security.denied" for event in events),
            "reviews": [task for task in record.get("review_tasks", []) if task.get("status") == "open"],
            "translations": [_translation_view(task) for task in record.get("translation_tasks", [])
                             if task.get("status") == "open"],
            "reason": _attention_reason(events),
            "runs": record.get("model_runs", []),
        }

    def reply_fields(case_id: str, record: dict[str, Any], codes: list[str]) -> tuple[list[dict[str, Any]], bool]:
        """The reply form for the Form B items, pre-filled with the pack's demonstration corrections if any."""
        corrections = reader.demo_corrections_for(case_id)
        values = apply_corrections(record["document"], corrections) if corrections else record["document"]
        fields = []
        for code in sorted(codes):
            for path, label, kind in REPLY_FIELDS.get(code, []):
                head, _, tail = path.partition(".")
                value = (values.get(head) or {}).get(tail) if tail else values.get(head)
                fields.append({"path": path, "label": label, "kind": kind, "value": value, "code": code})
        return fields, corrections is not None

    def case_view(case_id: str) -> dict[str, Any]:
        record = _read(lambda: reader.store.get(case_id))
        events = _read(lambda: reader.audit.events(case_id))
        outbox = _read(lambda: reader.store.outbox(case_id))
        document = record["document"]
        rules = reader.rules
        completeness = record.get("completeness")
        source = completeness["deficiencies"] if completeness else []
        if not completeness and record["state"] != "Received":
            source = [d.model_dump() for d in run_checklist(Filing.model_validate(document))]
        findings = [{**d, "title": rules.codes[d["code"]].title if d["code"] in rules.codes else d["code"],
                     "article": rules.codes[d["code"]].article if d["code"] in rules.codes else ""} for d in source]
        job = worker.job(case_id)
        label, badge = _state_badge(record, job)
        idle = not (job and job.running)
        pending = (record.get("pending_gate") or {}) if idle else {}
        gate = None
        if pending.get("gate") == FORM_B_GATE:
            codes = _codes(record, pending["proposal_id"])
            gate = {
                "role": pending["role"], "codes": codes,
                "preview": render_form_b(reader.form_b_template, case_id=case_id, court=document["court"],
                                         codes=codes, rules=rules),
                "choices": [{"code": code, "title": rules.codes[code].title, "article": rules.codes[code].article,
                             "checked": code in codes} for code in sorted(rules.rectifiable)],
                "blocked": [event["data"]["details"] for event in events if event["type"] == "gca.security.denied"],
            }
        drafts = record.get("drafts", [])
        signature = None
        if pending.get("gate") in (FORM_D_GATE, FORM_G_GATE):
            draft = next((d for d in drafts if d["draft_id"] == pending.get("draft_id")), None)
            signature = {"role": pending["role"], "draft": draft["text"] if draft else "", "gate": pending["gate"]}
        order = None
        if pending.get("gate") == FORM_E_GATE:
            draft = next(d for d in drafts if d["draft_id"] == pending["draft_id"])
            order = {"role": pending["role"], "judge_id": pending["judge_id"],
                     "judge": judge_label(pending["judge_id"]), "draft": draft["text"], "fields": draft["fields"],
                     "checks": draft["checks"], "critic_model": draft["critic_model"].split(":", 1)[-1],
                     "rounds": draft["rounds"], "same_family": draft["critic_model"] == worker.model_id}
        signed_orders = {d["order"]: d for d in drafts if d.get("status") == "signed"}
        claimant = None
        if pending.get("gate") == RECTIFICATION:
            claimant = {"deadline": pending["deadline"], "sent_at": pending.get("sent_at"),
                        "passed": court_clock.now() >= datetime.fromisoformat(pending["deadline"])}
        sent = [event for event in events if event["type"] == "gca.notice.sent"]
        form_b = [m for m in outbox if m["kind"] == "form_b_notice"]
        form_d = [m for m in outbox if m["kind"] == "form_d_rejection"]
        approver = sent[-1]["data"].get("approver") if sent else None
        shadow = [p for p in record.get("proposals", []) if p["status"] == "shadow"]
        signed = next((d for d in drafts if d.get("status") == "signed"), None)
        check = verify_chain(events)
        allocations = record.get("allocations", [])
        allocation = None
        if allocations:
            current, bundle = allocations[-1], allocations[-1]["bundle"]
            total = bundle["total_weight"]
            chosen = next(r for r in current["eligibility"] if r["judge_id"] == current["judge_id"])
            allocation = {
                **{key: current.get(key) for key in ("sequence", "judge_id", "status", "explanation",
                                                     "explanation_source", "decided_by", "decided_at", "ground")},
                "judge": current["label"], "pool_size": bundle["pool_size"], "total": total,
                "share": round(100 * chosen["weight"] / total, 1),
                "rows": [{**row, "share": round(100 * row["weight"] / total, 1) if row["eligible"] else None}
                         for row in current["eligibility"]],
                "entropy": bundle["entropy"], "commit": bundle["commit"], "reveal": bundle["reveal"],
                "seed": bundle["seed"], "point": bundle["point"],
                "earlier": [{"sequence": a["sequence"], "judge": a["label"], "status": a["status"],
                             "ground": reader.allocation_rules.grounds.get(a.get("ground") or "", "")}
                            for a in allocations[:-1]],
            }
        president = None
        if pending.get("gate") == ALLOCATION_GATE:
            president = {"role": pending["role"], "grounds": reader.allocation_rules.grounds}
        admissibility = None
        if pending.get("gate") == ADMISSIBILITY:
            admissibility = {"role": pending["role"], "codes": pending.get("codes", [])}
        screenings = record.get("screenings", [])
        screened = None
        if screenings:
            latest = screenings[-1]
            screened = {**latest, "score": percent(latest.get("probability")),
                        "by": latest.get("model") or latest.get("decider")}
        held = None
        if pending.get("gate") == SCREENING:
            held = {"role": pending["role"], "band": pending.get("band"), "score": percent(pending.get("probability"))}
        screen_notes = []
        for entry in screenings:
            review = entry.get("review") or {}
            if entry.get("outcome") == "unavailable":
                screen_notes.append(f"The injection gate could not screen the application ({entry.get('reason')}).")
            elif review.get("decision") == "release":
                screen_notes.append(f"The injection gate held the application ({percent(entry.get('probability'))}); "
                                    f"{review.get('by')} released it to the agents.")
        takeover = None
        if record["state"] == reader.graph.exception_state and idle:
            takeover = {"allocated": any(a.get("status") == "approved" for a in record.get("allocations", [])),
                        "choices": [{"code": code, "title": rules.codes[code].title}
                                    for code in sorted(rules.rectifiable)]}
        decision_checks = record.get("decision_checks", [])
        assessment = record.get("confidence") or {}
        checked = None
        if decision_checks and decision_checks[-1].get("outcome") != "settled":
            latest = decision_checks[-1]
            value = assessment.get("value")
            checked = {"summary": check_summary(latest), "by": latest.get("model") or latest.get("decider"),
                       "proposed": latest.get("proposed", []), "notes": assessment.get("notes", []),
                       "confidence": percent(value) if value is not None else None,
                       "act": f"{assessment.get('act', 0):.0%}",
                       "low": value is None or value < assessment.get("act", 1)}
        return {
            "case_id": case_id, "state": record["state"], "label": label, "badge": badge,
            "claimant": _party(document, "claimant"), "defendant": _party(document, "defendant"),
            "amount": _amount(document), "court": document.get("court"),
            "rows": _form_rows(document, findings, record.get("translation")), "findings": findings,
            "translation": {**record["translation"],
                            "detected_name": LANGUAGES.get(record["translation"].get("detected") or "",
                                                           "another language"),
                            "declared_name": LANGUAGES.get(record["translation"].get("declared") or "", "another")}
                           if record.get("translation") else None,
            "from_checklist_only": not completeness and bool(source),
            "status_text": STATUS_TEXT.get((completeness or {}).get("status", ""), ""),
            "agent_summary": (completeness or {}).get("summary", ""),
            "agent_model": _agent_model(events),
            "gate": gate, "signature": signature, "waiting_for_claimant": claimant,
            "allocation": allocation, "president": president, "order": order,
            "admissibility": admissibility, "takeover": takeover,
            "screened": screened, "held": held, "screen_notes": screen_notes, "withheld": tools_withheld(record),
            "checked": checked,
            "hearing_view": _hearing_view(record, pending, reader.scheduling_rules.max_rounds),
            "decisions": _decision_usage(screenings + decision_checks),
            "service": {**(record.get("service") or {}), "pending": pending.get("gate") == SERVICE,
                        "opposition_open": pending.get("gate") == OPPOSITION},
            "opposition": record.get("opposition"), "issued": signed_orders.get("Form E"),
            "enforceable": signed_orders.get("Form G"),
            "rectifications": record.get("rectifications", []),
            "outcome": {
                "notice": form_b[-1]["payload"]["text"] if form_b else None,
                "sent_at": sent[-1]["time"] if sent else None,
                "sent_by": f"approved by a {approver['role']}" if approver else "by the agent, under post-review",
                "reason": _attention_reason(events),
                "shadow_codes": sorted(shadow[-1]["arguments"].get("deficiency_codes") or []) if shadow else [],
                "reviews": [{"index": i, **task} for i, task in enumerate(record.get("review_tasks", []))
                            if task.get("status") == "open"],
                "closed_reviews": [task for task in record.get("review_tasks", []) if task.get("status") == "closed"],
                "rejection": form_d[-1]["payload"]["text"] if form_d else None, "signed": signed,
            },
            "steps": _steps(events, record),
            "translations": [_translation_view(task) for task in record.get("translation_tasks", [])
                             if task.get("status") in ("open", "approved")],
            "timings": _timings(events, record),
            "usage": _usage(record.get("model_runs", [])),
            "audit": {"ok": check.ok, "count": check.events, "head": check.head, "error": check.error,
                      "index": check.index, "rows": _audit_rows(events)},
            "versions": events[-1]["data"].get("versions", {}) if events else {},
        }

    @app.get("/", response_class=HTMLResponse)
    def queue(request: Request) -> Response:
        cases = [summary(case_id) for case_id in _read(reader.store.case_ids)]
        cases.sort(key=lambda c: c["received"], reverse=True)
        starting = [job.case_id for job in worker.running()
                    if job.kind == "run" and not reader.store.exists(job.case_id)]
        seed_rows = []
        for case_id, filing in seeds.items():
            label = labels.get(case_id, {})
            codes = ", ".join(label.get("codes", []))
            expected = label.get("status", "unlabelled") + (f": {codes}" if codes else "")
            note = label.get("note", "")
            document = filing.model_dump(mode="json")
            seed_rows.append({
                "id": case_id, "claimant": _party(document, "claimant"), "defendant": _party(document, "defendant"),
                "amount": _amount(document), "language": LANGUAGES.get(filing.language, filing.language),
                "lodged": reader.store.exists(case_id),
                "expected": expected + (f". {note[:1].upper()}{note[1:]}" if note else ""),
            })
        return page(request, "queue.html", {
            "cases": cases, "starting": starting, "seeds": seed_rows, "modes": mode_choices(), "models": models,
            "waiting": sorted((c for c in cases if c["waiting"]), key=_least_certain_first),
            "judge": [c for c in cases if c["judge_due"]],
            "president": [c for c in cases if c["president_due"]],
            "held": [c for c in cases if c["screening_due"]],
            "bookings": [c for c in cases if c["booking_due"]],
            "decisions": _decision_usage([entry for c in cases for entry in c["screenings"] + c["decision_checks"]]),
            "claimant": sorted((c for c in cases if c["claimant_due"]), key=lambda c: c["claimant_due"]),
            "parties": [c for c in cases if c["defendant_due"] or c["service_due"]],
            "attention": [c for c in cases if c["state"] == "NeedsAttention" and c["badge"] == "alert"],
            "reviews": sorted((c for c in cases if c["reviews"]), key=_least_certain_first),
            "translations": sorted(({**task, "case_id": c["case_id"]} for c in cases for task in c["translations"]),
                                   key=lambda task: task.get("requested_at") or ""),
            "promotions": reader.governance.proposals(status="pending"),
            "usage": _usage([run for c in cases for run in c["runs"]]),
            "checked": sum(1 for c in cases if c["runs"]),
            "priced": sum(1 for c in cases if any(run.get("total_tokens") is not None for run in c["runs"])),
        })

    @app.get("/lodge", response_class=HTMLResponse)
    def lodge_form(request: Request, seed: str = "") -> Response:
        if seed and seed not in seeds:
            raise HTTPException(404, "Unknown seed filing")
        base = seeds[seed] if seed else next(iter(seeds.values()))
        draft = base.model_copy(update={"filing_id": next_free(base.filing_id)})
        text = json.dumps(draft.model_dump(mode="json"), indent=2, ensure_ascii=False)
        context = {"filing_json": text, "mode": "", "modes": mode_choices(), "model": "", "models": models,
                   "error": None}
        return page(request, "lodge.html", context)

    @app.post("/lodge")
    def lodge(request: Request, seed: Annotated[str, Form()] = "", filing_json: Annotated[str, Form()] = "",
              mode: Annotated[str, Form()] = "", model: Annotated[str, Form()] = "") -> Response:
        run_mode, scripted = _parse_mode(mode), _parse_model(model)

        def refuse(error: str) -> Response:
            context = {"filing_json": filing_json, "mode": mode, "modes": mode_choices(), "model": model,
                       "models": models, "error": error}
            return page(request, "lodge.html", context, status_code=400)

        with lodge_lock:
            if filing_json.strip():
                try:
                    filing = Filing.model_validate_json(filing_json)
                except ValidationError as exc:
                    problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'JSON'}: {e['msg']}" for e in exc.errors())
                    return refuse(f"The application is not valid Form A JSON. {problems}")
                if not CASE_ID.fullmatch(filing.filing_id):
                    return refuse("The filing ID must use capital letters, digits and hyphens, e.g. EPO-2026-0101.")
                if taken(filing.filing_id):
                    return refuse(f"Case {filing.filing_id} already exists. Choose another filing ID.")
            elif seed in seeds:
                filing = seeds[seed].model_copy(update={"filing_id": next_free(seed)})
            else:
                raise HTTPException(404, "Unknown seed filing")
            start(filing, run_mode, scripted)
        return RedirectResponse(f"/cases/{filing.filing_id}", status_code=303)

    @app.post("/lodge/all")
    def lodge_all(mode: Annotated[str, Form()] = "", model: Annotated[str, Form()] = "") -> Response:
        run_mode, scripted = _parse_mode(mode), _parse_model(model)
        with lodge_lock:
            for case_id, filing in seeds.items():
                if not taken(case_id):
                    start(filing, run_mode, scripted)
        return RedirectResponse("/?msg=lodged-all", status_code=303)

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    def case(request: Request, case_id: str) -> Response:
        _check_case_id(case_id)
        job = worker.job(case_id)
        if not reader.store.exists(case_id) and job is None:
            raise HTTPException(404, "Unknown case")
        view = case_view(case_id) if reader.store.exists(case_id) else None
        running = job is not None and job.running and job.kind in PROGRESS
        record = _read(lambda: reader.store.get(case_id)) if view else None
        context = {"case_id": case_id, "c": view, "job": _job_view(job), "running": running,
                   "done": not running, "steps": view["steps"] if view else [], "queued": view is None,
                   "progress": PROGRESS.get(job.kind if job else "run", PROGRESS["run"]),
                   "signer": signer(request, record)}
        return page(request, "case.html", context)

    @app.get("/cases/{case_id}/progress", response_class=HTMLResponse)
    def progress(request: Request, case_id: str) -> Response:
        _check_case_id(case_id)
        job = worker.job(case_id)
        exists = reader.store.exists(case_id)
        record = _read(lambda: reader.store.get(case_id)) if exists else None
        events = _read(lambda: reader.audit.events(case_id)) if exists else []
        context = {"case_id": case_id, "done": job is None or not job.running, "queued": not exists,
                   "job": _job_view(job), "steps": _steps(events[progress_from.get(case_id, 0):], record),
                   "progress": PROGRESS.get(job.kind if job else "run", PROGRESS["run"])}
        return page(request, "_progress.html", context)

    def back_to(case_id: str, message: str) -> Response:
        return RedirectResponse(f"/cases/{case_id}?msg={message}", status_code=303)

    def existing(case_id: str) -> dict[str, Any]:
        _check_case_id(case_id)
        if not reader.store.exists(case_id):
            raise HTTPException(404, "Unknown case")
        return _read(lambda: reader.store.get(case_id))

    @app.post("/cases/{case_id}/decision")
    def decision(request: Request, case_id: str, action: Annotated[str, Form()],
                 codes: Annotated[list[str] | None, Form()] = None) -> Response:
        record = existing(case_id)
        pending = record.get("pending_gate") or {}
        if pending.get("gate") != FORM_B_GATE:
            return back_to(case_id, "not-waiting")
        chosen = sorted(set(codes or []))
        if any(code not in reader.rules.codes for code in chosen):
            raise HTTPException(400, "Unknown deficiency code")
        who = acting_as(request)
        if action == "reject":
            verdict = GateDecision(decision="reject", by=who["id"], role=who["role"])
        elif action == "approve":
            if not chosen:
                return back_to(case_id, "choose")
            if chosen == _codes(record, pending["proposal_id"]):
                verdict = GateDecision(decision="approve", by=who["id"], role=who["role"])
            else:
                verdict = GateDecision(decision="amend", by=who["id"], role=who["role"], amended_codes=chosen)
        else:
            raise HTTPException(400, "Unknown action")
        job = resume(case_id, "decision", lambda rt: decide(rt, case_id, verdict))
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: %s by %s (%s)", case_id, verdict.decision, who["id"], who["role"])
        return back_to(case_id, "failed" if job.error else "decided")

    @app.post("/cases/{case_id}/signature")
    def signature(request: Request, case_id: str, action: Annotated[str, Form()]) -> Response:
        record = existing(case_id)
        if action not in ("sign", "decline"):
            raise HTTPException(400, "Unknown action")
        if (record.get("pending_gate") or {}).get("gate") not in (FORM_D_GATE, FORM_G_GATE):
            return back_to(case_id, "not-waiting")
        who = signer(request, record)
        verdict = SignatureDecision(decision=action, by=who["id"], role=who["role"])
        job = resume(case_id, "decision", lambda rt: sign(rt, case_id, verdict))
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: %s by %s (%s)", case_id, action, who["id"], who["role"])
        return back_to(case_id, "failed" if job.error else "signed")

    @app.post("/cases/{case_id}/order")
    def order_decision(request: Request, case_id: str, action: Annotated[str, Form()],
                       confirmed: Annotated[list[str] | None, Form()] = None,
                       claim_summary: Annotated[str, Form()] = "") -> Response:
        record = existing(case_id)
        if action not in ("sign", "decline"):
            raise HTTPException(400, "Unknown action")
        pending = record.get("pending_gate") or {}
        if pending.get("gate") != FORM_E_GATE:
            return back_to(case_id, "not-waiting")
        draft = next(d for d in record.get("drafts", []) if d["draft_id"] == pending["draft_id"])
        critical = {field["key"] for field in draft["fields"] if field["critical"]}
        if action == "sign" and not critical <= set(confirmed or []):
            return back_to(case_id, "unconfirmed")
        if len(claim_summary) > 2000:
            raise HTTPException(400, "The description is too long")
        who = signer(request, record)
        verdict = OrderDecision(decision=action, by=who["id"], role=who["role"], confirmed=sorted(confirmed or []),
                                claim_summary=claim_summary.strip() or None)
        job = resume(case_id, "decision", lambda rt: sign_order(rt, case_id, verdict))
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: order %s by %s (%s)", case_id, action, who["id"], who["role"])
        return back_to(case_id, "failed" if job.error else "signed")

    @app.post("/cases/{case_id}/screening")
    def screening_review(request: Request, case_id: str, action: Annotated[str, Form()],
                         note: Annotated[str, Form()] = "") -> Response:
        if action not in ("release", "handle") or len(note) > 1000:
            raise HTTPException(400, "Unknown action")
        pending = existing(case_id).get("pending_gate") or {}
        if pending.get("gate") != SCREENING:
            return back_to(case_id, "not-waiting")
        who = acting_as(request)
        verdict = ScreeningDecision(decision=action, by=who["id"], role=who["role"], note=note.strip())
        agents_next = action == "release" and who["role"] == pending.get("role")
        progress_from[case_id] = len(_read(lambda: reader.audit.events(case_id)))
        job = resume(case_id, "run" if agents_next else "decision", lambda rt: review_screening(rt, case_id, verdict),
                     wait=not agents_next)
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: held application %s by %s (%s)", case_id, action, who["id"], who["role"])
        if job.error:
            return back_to(case_id, "failed")
        if who["role"] != pending.get("role"):
            return back_to(case_id, "decided")
        return back_to(case_id, "released" if action == "release" else "handled")

    @app.post("/cases/{case_id}/admissibility")
    def admissibility(request: Request, case_id: str, decision: Annotated[str, Form()],
                      note: Annotated[str, Form()] = "") -> Response:
        if decision not in ("admissible", "inadmissible") or len(note) > 1000:
            raise HTTPException(400, "Unknown decision")
        if (existing(case_id).get("pending_gate") or {}).get("gate") != ADMISSIBILITY:
            return back_to(case_id, "not-waiting")
        who = acting_as(request)
        verdict = AdmissibilityDecision(decision=decision, by=who["id"], role=who["role"], note=note.strip())
        agents_next = decision == "admissible" and who["role"] == "judge"  # allocation follows
        progress_from[case_id] = len(_read(lambda: reader.audit.events(case_id)))
        job = resume(case_id, "run" if agents_next else "decision",
                     lambda rt: decide_admissibility(rt, case_id, verdict), wait=not agents_next)
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: %s, by %s (%s)", case_id, decision, who["id"], who["role"])
        return back_to(case_id, "failed" if job.error else "decided")

    @app.post("/cases/{case_id}/takeover")
    def takeover(request: Request, case_id: str, outcome: Annotated[str, Form()],
                 codes: Annotated[list[str] | None, Form()] = None) -> Response:
        if outcome not in ("complete", "form_b", "refer", "redraft"):
            raise HTTPException(400, "Unknown outcome")
        if existing(case_id)["state"] != reader.graph.exception_state:
            return back_to(case_id, "not-waiting")
        who = acting_as(request)
        if who["role"] != "registrar":
            return back_to(case_id, "registrar-only")
        if outcome == "form_b" and not codes:
            return back_to(case_id, "choose")
        order = Takeover(case_id=case_id, outcome=outcome, codes=sorted(set(codes or [])), by=who["id"],
                         role=who["role"])
        kind = {"complete": "run", "redraft": "drafting"}.get(outcome, "decision")
        progress_from[case_id] = len(_read(lambda: reader.audit.events(case_id)))
        job = resume(case_id, kind, lambda rt: take_over(rt, case_id, order), wait=kind == "decision")
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: taken over by %s (%s)", case_id, who["id"], outcome)
        return back_to(case_id, "failed" if job.error else "taken-over")

    @app.post("/cases/{case_id}/service")
    def service(case_id: str) -> Response:
        if (existing(case_id).get("pending_gate") or {}).get("gate") != SERVICE:
            return back_to(case_id, "not-waiting")
        job = resume(case_id, "decision", lambda rt: record_service(rt, case_id))
        if job is None:
            return back_to(case_id, "busy")
        return back_to(case_id, "failed" if job.error else "served")

    @app.post("/cases/{case_id}/booking")
    def booking(request: Request, case_id: str, action: Annotated[str, Form()]) -> Response:
        if action not in ("approve", "reject"):
            raise HTTPException(400, "Unknown action")
        if (existing(case_id).get("pending_gate") or {}).get("gate") != BOOKING_GATE:
            return back_to(case_id, "not-waiting")
        who = acting_as(request)
        decision = BookingDecision(decision=action, by=who["id"], role=who["role"])
        job = resume(case_id, "decision", lambda rt: decide_booking(rt, case_id, decision))
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: hearing booking %s by %s (%s)", case_id, action, who["id"], who["role"])
        return back_to(case_id, "failed" if job.error else "booked")

    @app.post("/cases/{case_id}/adjournment")
    def adjournment(request: Request, case_id: str, action: Annotated[str, Form()]) -> Response:
        record = existing(case_id)
        if action not in ("sign", "decline"):
            raise HTTPException(400, "Unknown action")
        if (record.get("pending_gate") or {}).get("gate") != ADJOURNMENT_GATE:
            return back_to(case_id, "not-waiting")
        who = signer(request, record)
        if who["role"] != "judge":
            return back_to(case_id, "judge-only")
        decision = AdjournmentDecision(decision=action, by=who["id"], role=who["role"])
        job = resume(case_id, "decision", lambda rt: sign_adjournment(rt, case_id, decision))
        if job is None:
            return back_to(case_id, "busy")
        return back_to(case_id, "failed" if job.error else "adjourned")

    @app.post("/cases/{case_id}/hearing-held")
    def hearing_held(request: Request, case_id: str) -> Response:
        record = existing(case_id)
        if (record.get("pending_gate") or {}).get("gate") != HEARING:
            return back_to(case_id, "not-waiting")
        who = signer(request, record)
        if who["role"] != "judge":
            return back_to(case_id, "judge-only")
        job = resume(case_id, "decision", lambda rt: record_hearing(rt, case_id, by=who["id"], role=who["role"]))
        if job is None:
            return back_to(case_id, "busy")
        return back_to(case_id, "failed" if job.error else "held")

    @app.post("/cases/{case_id}/adjournment-request")
    def adjournment_request(case_id: str, party: Annotated[str, Form()],
                            reason: Annotated[str, Form()] = "") -> Response:
        if party not in ("claimant", "defendant"):
            raise HTTPException(400, "Unknown party")
        if (existing(case_id).get("pending_gate") or {}).get("gate") != HEARING:
            return RedirectResponse(f"/cases/{case_id}/party?msg=not-waiting", status_code=303)
        job = resume(case_id, "decision", lambda rt: request_adjournment(rt, case_id, party, reason.strip()[:1000]))
        if job is None:
            return RedirectResponse(f"/cases/{case_id}/party?msg=busy", status_code=303)
        message = "failed" if job.error else "adjournment-requested"
        return RedirectResponse(f"/cases/{case_id}/party?msg={message}", status_code=303)

    @app.post("/cases/{case_id}/offer-answer")
    async def offer_answer(request: Request, case_id: str) -> Response:
        record = existing(case_id)
        pending = record.get("pending_gate") or {}
        form = await request.form()
        party = str(form.get("party", ""))
        if pending.get("gate") != RESPONSES or party not in (pending.get("waiting_for") or []):
            return RedirectResponse(f"/cases/{case_id}/party?msg=not-waiting", status_code=303)
        slots = record["hearing_rounds"][-1]["offer"]["slots"]
        answers = [SlotAnswerEntry(slot_id=slot["slot_id"], available=form.get(f"slot-{index}") == "yes",
                                   reason=None if form.get(f"slot-{index}") == "yes" else "other")
                   for index, slot in enumerate(slots)]
        message = str(form.get("message", ""))[:2000]
        job = resume(case_id, "decision", lambda rt: answer_offer(rt, case_id, party, answers, message))
        if job is None:
            return RedirectResponse(f"/cases/{case_id}/party?msg=busy", status_code=303)
        return RedirectResponse(f"/cases/{case_id}/party?msg={'failed' if job.error else 'answered'}",
                                status_code=303)

    @app.post("/cases/{case_id}/allocation")
    def allocation_decision(request: Request, case_id: str, action: Annotated[str, Form()],
                            ground: Annotated[str, Form()] = "") -> Response:
        record = existing(case_id)
        if action not in ("approve", "reject"):
            raise HTTPException(400, "Unknown action")
        if (record.get("pending_gate") or {}).get("gate") != ALLOCATION_GATE:
            return back_to(case_id, "not-waiting")
        if action == "reject" and not ground:
            return back_to(case_id, "ground")
        if ground and ground not in reader.allocation_rules.grounds:
            raise HTTPException(400, "Not a ground on the closed list")
        who = acting_as(request)
        verdict = AllocationDecision(decision=action, by=who["id"], role=who["role"], ground=ground or None)
        # Approval goes on to drafting, and a rejection to a new draw: both involve an agent, so don't wait for them.
        progress_from[case_id] = len(_read(lambda: reader.audit.events(case_id)))
        job = resume(case_id, "drafting" if action == "approve" else "run",
                     lambda rt: decide_allocation(rt, case_id, verdict), wait=False)
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: allocation %s by %s (%s)", case_id, action, who["id"], who["role"])
        return back_to(case_id, "allocated")

    def draws(case_id: str) -> list[dict[str, Any]]:
        allocations = existing(case_id).get("allocations", [])
        if not allocations:
            raise HTTPException(404, "No allocation draw for this case")
        return allocations

    @app.get("/cases/{case_id}/allocation", response_class=HTMLResponse)
    def allocation_proof(request: Request, case_id: str) -> Response:
        allocations = draws(case_id)
        ledger = _read(lambda: reader.ledger.entries())
        mine = [{"seq": e["seq"], "time": e["time"], "kind": e["kind"], "digest": e["digest"],
                 "sequence": e["body"].get("sequence")} for e in ledger if e["body"].get("subject") == case_id]
        checked = []
        for allocation in allocations:
            bundle = allocation["bundle"]
            checked.append({
                "sequence": allocation["sequence"], "judge": allocation["label"], "status": allocation["status"],
                "ground": reader.allocation_rules.grounds.get(allocation.get("ground") or "", ""),
                "bundle": bundle, "party": verify(bundle, reader.ledger, reader.entropy_sources),
                "auditor": verify(bundle, reader.ledger, reader.entropy_sources, allocation["pool"]),
            })
        flags = [flag for flag in audit_draws(reader.ledger) if flag["subject"] == case_id]
        return page(request, "allocation.html", {"case_id": case_id, "draws": checked, "ledger": mine,
                                                 "flags": flags, "rules_version": reader.allocation_rules.version})

    @app.get("/cases/{case_id}/allocation/proof.json")
    def allocation_bundle(case_id: str) -> Response:
        bundles = [allocation["bundle"] for allocation in draws(case_id)]
        return JSONResponse(bundles, headers={"Content-Disposition": f'inline; filename="{case_id}-draws.json"'})

    @app.post("/cases/{case_id}/time-limit")
    def time_limit(case_id: str) -> Response:
        pending = existing(case_id).get("pending_gate") or {}
        if pending.get("gate") not in (RECTIFICATION, OPPOSITION):
            return back_to(case_id, "not-waiting")
        court_clock.advance_to(datetime.fromisoformat(pending["deadline"]) + timedelta(days=1))
        fire_due_time_limits()
        log.info("Court clock moved to %s", _date(court_clock.now()))
        return back_to(case_id, "clock")

    @app.post("/clock/advance")
    def advance_clock(days: Annotated[int, Form()] = 31) -> Response:
        if not 1 <= days <= 366:
            raise HTTPException(400, "Move the clock forward by 1 to 366 days")
        court_clock.advance(timedelta(days=days))
        fire_due_time_limits()
        log.info("Court clock moved to %s", _date(court_clock.now()))
        return RedirectResponse("/?msg=clock", status_code=303)

    @app.post("/cases/{case_id}/review")
    def review(request: Request, case_id: str, index: Annotated[int, Form()],
               outcome: Annotated[str, Form()]) -> Response:
        tasks = existing(case_id).get("review_tasks", [])
        if outcome not in ("correct", "incorrect") or not 0 <= index < len(tasks):
            raise HTTPException(400, "Unknown review")
        who = acting_as(request)
        if who["role"] != tasks[index]["role"]:
            return back_to(case_id, "wrong-role")

        async def work(rt: Runtime) -> None:
            record_review(rt, case_id, index, outcome=outcome, by=who["id"], role=who["role"])

        job = resume(case_id, "review", work)
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: post-review outcome '%s' by %s", case_id, outcome, who["id"])
        return back_to(case_id, "failed" if job.error else "reviewed")

    @app.post("/cases/{case_id}/translation")
    def translation_approval(request: Request, case_id: str, task_id: Annotated[str, Form()],
                             text: Annotated[str, Form()] = "", language: Annotated[str, Form()] = "") -> Response:
        task = next((t for t in existing(case_id).get("translation_tasks", []) if t["task_id"] == task_id), None)
        if task is None or len(text) > 100_000 or (language and language not in LANGUAGE_NAMES):
            raise HTTPException(400, "Unknown translation task or language, or a translation too long")
        if task["status"] != "open":
            return back_to(case_id, "not-waiting")
        who = acting_as(request)
        if who["role"] != TRANSLATOR_ROLE:
            return back_to(case_id, "translator-only")
        if not text.strip():
            return back_to(case_id, "empty-translation")
        if not (task["language"] or language):
            return back_to(case_id, "choose-language")
        job = resume(case_id, "translation",
                     lambda rt: approve_translation(rt, case_id, task_id, text=text, by=who["id"], role=who["role"],
                                                    language=None if task["language"] else language))
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: translation %s approved by %s", case_id, task_id, who["id"])
        return back_to(case_id, "failed" if job.error else "translated" if task["tier"] == 2 else "certified")

    @app.post("/persona")
    def switch_persona(persona: Annotated[str, Form()], back: Annotated[str, Form()] = "/") -> Response:
        if persona not in PERSONAS:
            raise HTTPException(400, "Unknown identity")
        target = back if back.startswith("/") and not back.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(PERSONA_COOKIE, persona, httponly=True, samesite="lax")
        return response

    @app.post("/theme")
    def switch_theme(theme: Annotated[str, Form()], back: Annotated[str, Form()] = "/") -> Response:
        """The theme switch without JavaScript. With it, console.js sets the same cookie and reloads nothing."""
        if theme not in THEMES:
            raise HTTPException(400, "Unknown theme")
        target = back if back.startswith("/") and not back.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(THEME_COOKIE, theme, max_age=365 * 86400, samesite="lax")
        return response

    def party_page(request: Request, case_id: str, *, errors: list[str] | None = None,
                   submitted: dict[str, Any] | None = None, status_code: int = 200) -> Response:
        record = existing(case_id)
        events = _read(lambda: reader.audit.events(case_id))
        outbox = _read(lambda: reader.store.outbox(case_id))
        job = worker.job(case_id)
        pending = record.get("pending_gate") or {}
        reply = None
        if pending.get("gate") == RECTIFICATION and not (job and job.running):
            fields, demo = reply_fields(case_id, record, pending.get("codes", []))
            for field in fields:
                if submitted is not None:
                    field["value"] = submitted.get(field["path"])
            reply = {"deadline": pending["deadline"], "fields": fields, "demo": demo and submitted is None,
                     "errors": errors or []}
        document = record["document"]
        idle = not (job and job.running)
        offer = None
        if pending.get("gate") == RESPONSES and idle:
            latest = record["hearing_rounds"][-1]
            offer = {"waiting_for": pending.get("waiting_for") or [], "deadline": pending["deadline"],
                     "round": latest["round"],
                     "slots": [{**slot, "text": _slot_text(slot["slot_id"])} for slot in latest["offer"]["slots"]]}
        hearing = record.get("hearing") if pending.get("gate") == HEARING and idle else None
        context = {
            "case_id": case_id, "claimant": _party(document, "claimant"), "defendant": _party(document, "defendant"),
            "entries": party_view(events), "check": verify_chain(events), "reply": reply,
            "draw": bool(record.get("allocations")),
            "opposition": ({"deadline": pending["deadline"],
                            "firms": {firm_id: firm["name"] for firm_id, firm in reader.calendars.firms.items()},
                            "default": reader.calendars.representation.get("defendant")}
                           if pending.get("gate") == OPPOSITION and idle else None),
            "offer": offer, "hearing": {**hearing, "text": _slot_text(hearing["slot_id"])} if hearing else None,
            "notices": [_notice(m) for m in outbox if "text" in m["payload"]],
            "checking": bool(job and job.running),
        }
        return page(request, "party.html", context, status_code=status_code)

    @app.get("/cases/{case_id}/party", response_class=HTMLResponse)
    def party(request: Request, case_id: str) -> Response:
        return party_page(request, case_id)

    @app.post("/cases/{case_id}/opposition")
    def opposition(case_id: str, statement: Annotated[str, Form()] = "",
                   representative: Annotated[str, Form()] = "") -> Response:
        if (existing(case_id).get("pending_gate") or {}).get("gate") != OPPOSITION:
            return RedirectResponse(f"/cases/{case_id}/party?msg=not-waiting", status_code=303)
        if len(statement) > 4000:
            raise HTTPException(400, "The statement is too long")
        if representative not in ("", "portal", *reader.calendars.firms):
            raise HTTPException(400, "Unknown representative")
        job = resume(case_id, "decision",
                     lambda rt: lodge_opposition(rt, case_id, statement.strip(), representative or None))
        if job is None:
            return RedirectResponse(f"/cases/{case_id}/party?msg=busy", status_code=303)
        log.info("%s: opposition lodged by the defendant", case_id)
        return RedirectResponse(f"/cases/{case_id}/party?msg={'failed' if job.error else 'opposed'}", status_code=303)

    @app.post("/cases/{case_id}/reply")
    async def reply(request: Request, case_id: str) -> Response:
        record = existing(case_id)
        pending = record.get("pending_gate") or {}
        if pending.get("gate") != RECTIFICATION:
            return RedirectResponse(f"/cases/{case_id}/party?msg=not-waiting", status_code=303)
        form = await request.form()
        document = copy.deepcopy(record["document"])
        submitted: dict[str, Any] = {}
        for code in pending.get("codes", []):
            for path, _, kind in REPLY_FIELDS.get(code, []):
                text = form.get(path)
                value = path in form if kind == "checkbox" else (str(text).strip() if text is not None else "") or None
                submitted[path] = value
                head, _, tail = path.partition(".")
                if tail:
                    document[head] = {**(document.get(head) or {}), tail: value}
                else:
                    document[head] = value
        try:
            filing = Filing.model_validate(document)
        except ValidationError as exc:
            errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
            return party_page(request, case_id, errors=errors, submitted=submitted, status_code=400)
        progress_from[case_id] = len(_read(lambda: reader.audit.events(case_id)))
        job = resume(case_id, "run", lambda rt: rectify(rt, case_id, filing), wait=False)
        if job is None:
            return back_to(case_id, "busy")
        log.info("%s: the claimant replied to Form B", case_id)
        return back_to(case_id, "replied")

    @app.get("/cases/{case_id}/tamper", response_class=HTMLResponse)
    def tamper(request: Request, case_id: str) -> Response:
        _check_case_id(case_id)
        events = _read(lambda: reader.audit.events(case_id)) if reader.store.exists(case_id) else []
        if len(events) < 3:
            raise HTTPException(404, "This case has too few audit events to show tampering")
        candidates = [i for i, e in enumerate(events[:-1]) if e["type"] == "gca.gate.decided"]
        candidates += [i for i, e in enumerate(events[:-1]) if e["data"]["actor"]["kind"] == "agent"]
        index = candidates[0] if candidates else 1
        forged = copy.deepcopy(events)
        data = forged[index]["data"]
        if data.get("decision") in ("approve", "amend", "reject"):
            before, after = data["decision"], "reject" if data["decision"] != "reject" else "approve"
            field, data["decision"] = "decision", after
        elif data["actor"]["kind"] == "agent":
            before, after = data["actor"]["kind"], "human"
            field, data["actor"] = "actor", {"kind": "human", "id": "registrar-7", "role": "registrar"}
        else:
            before, after = data["summary"], data["summary"] + " (edited)"
            field, data["summary"] = "summary", after

        def rehash(chain: list[dict[str, Any]], position: int) -> None:
            chain[position]["hash"] = sha256_of({k: v for k, v in chain[position].items() if k != "hash"})

        rehashed = copy.deepcopy(forged)
        rehash(rehashed, index)
        rewritten = copy.deepcopy(forged)
        for position in range(index, len(rewritten)):
            if position:
                rewritten[position]["prevhash"] = rewritten[position - 1]["hash"]
            rehash(rewritten, position)
        return page(request, "tamper.html", {
            "case_id": case_id, "number": index + 1, "event_type": events[index]["type"], "field": field,
            "before": before, "after": after, "original_head": events[-1]["hash"],
            "attempts": [verify_chain(forged), verify_chain(rehashed), verify_chain(rewritten)],
            "forged_head": rewritten[-1]["hash"],
        })

    @app.get("/cases/{case_id}/trace", response_class=HTMLResponse)
    def case_trace(request: Request, case_id: str, everything: int = 0) -> Response:
        _check_case_id(case_id)
        if not reader.store.exists(case_id):
            raise HTTPException(404, "Unknown case")
        if traces is not None:
            telemetry.flush()
        spans = telemetry.read_trace(traces, case_id) if traces is not None else []
        return page(request, "trace.html", {
            "case_id": case_id, "groups": _trace_view(spans, bool(everything)), "tracing": traces is not None,
            "everything": bool(everything), "count": len(spans), "spans_file": str(traces or ""),
            "trace_id": f"{telemetry.case_trace_id(case_id):032x}",
            "otlp": os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.environ.get(
                "OTEL_EXPORTER_OTLP_ENDPOINT")})

    @app.get("/ops", response_class=HTMLResponse)
    def ops(request: Request) -> Response:
        cases = {case_id: (_read(lambda c=case_id: reader.store.get(c)),
                           _read(lambda c=case_id: reader.audit.events(c)))
                 for case_id in _read(reader.store.case_ids)}
        summary = operations.summarize(cases, PRICES)
        costs = sorted(({"case_id": case_id, "state": cases[case_id][0]["state"], **cost}
                        for case_id, cost in summary["costs"].items()), key=lambda row: -row["eur"])
        labels = {**operations.AGENT_PROPOSAL_GATES, "post_review": "Post-review"}
        return page(request, "ops.html", {"ops": summary, "costs": costs, "labels": labels, "gates": GATE_LABELS,
                                          "tracing": traces is not None})

    def governance_view() -> dict[str, Any]:
        gov = reader.governance
        engine = gov.apply()
        agents = []
        for agent_id, manifest in sorted(engine.manifests.items()):
            mode = engine.mode_for(agent_id)
            rules = gov.rules.agents.get(agent_id)
            agents.append({
                "id": agent_id, "ceiling": f"L{manifest.ceiling.value}", "mode": mode.value, "text": MODE_TEXT[mode],
                "file_mode": gov.base.mode_for(agent_id).value, "rules": rules,
                "evidence": gov.evidence(agent_id, mode) if rules and mode in gov.rules.ladder else None,
                "suspended": mode is Mode.SUSPENDED})
        trail = gov.audit.events(GOVERNANCE_TRAIL)
        return {"agents": agents, "pending": gov.proposals(status="pending"),
                "decided": [p for p in reversed(gov.proposals()) if p["status"] != "pending"][:10],
                "changes": list(reversed(gov.changes())), "version": gov.version(), "rules": gov.rules,
                "trail": verify_chain(trail), "trail_count": len(trail),
                "role": gov.rules.governance_role.replace("_", " ")}

    @app.get("/governance", response_class=HTMLResponse)
    def governance(request: Request) -> Response:
        return page(request, "governance.html", {"g": governance_view()})

    @app.post("/governance/proposals/{proposal_id}")
    def governance_proposal(request: Request, proposal_id: str, action: Annotated[str, Form()],
                            note: Annotated[str, Form()] = "") -> Response:
        who = acting_as(request)
        try:
            if action == "approve":
                reader.governance.approve(proposal_id, by=who["id"], role=who["role"])
                message = "promoted"
            else:
                reader.governance.decline(proposal_id, by=who["id"], role=who["role"], note=note.strip()[:300])
                message = "declined"
        except PermissionError:
            message = "governance-only"
        except ValueError:
            message = "stale"
        log.info("Governance: %s %s by %s (%s): %s", action, proposal_id, who["id"], who["role"], message)
        return RedirectResponse(f"/governance?msg={message}", status_code=303)

    @app.post("/governance/agents/{agent_id}")
    def governance_agent(request: Request, agent_id: str, action: Annotated[str, Form()],
                         reason: Annotated[str, Form()] = "") -> Response:
        if agent_id not in reader.engine.manifests:
            raise HTTPException(404, "Unknown agent")
        who = acting_as(request)
        try:
            if action == "suspend":
                reader.governance.suspend(agent_id, by=who["id"], role=who["role"], reason=reason.strip()[:300])
                message = "suspended"
            else:
                reader.governance.reinstate(agent_id, by=who["id"], role=who["role"])
                message = "reinstated"
        except PermissionError:
            message = "governance-only"
        except ValueError:
            message = "stale"
        log.info("Governance: %s %s by %s (%s): %s", action, agent_id, who["id"], who["role"], message)
        return RedirectResponse(f"/governance?msg={message}", status_code=303)

    @app.get("/cases/{case_id}/audit.jsonl", response_class=PlainTextResponse)
    def audit_log(case_id: str) -> Response:
        _check_case_id(case_id)
        events = _read(lambda: reader.audit.events(case_id))
        if not events:
            raise HTTPException(404, "No audit trail for this case")
        lines = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
        return PlainTextResponse(lines, media_type="text/plain; charset=utf-8")

    @app.get("/healthz")
    def healthz() -> Response:
        return JSONResponse({"status": "ok", "model": model_badge(), "running": len(worker.running())})

    return app
