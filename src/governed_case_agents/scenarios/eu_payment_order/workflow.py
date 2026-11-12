"""Supervisor workflow for the first slice (ADR-001): the Filing Completeness agent and the deficiency branch.

One workflow instance runs per matter and is named after the case. Wherever it waits, it stops with a checkpoint
and holds no compute: at the registrar gate, for the claimant's reply to Form B or the end of its time limit, and at
the judge's signature. When a decision or event arrives, any process can resume it from that checkpoint.
"""

from __future__ import annotations

import difflib
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from agent_framework import (
    Executor,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowRunResult,
    WorkflowRunState,
    handler,
    register_checkpoint_type,
    response_handler,
)
from pydantic import BaseModel

from ...core import checkpoints, resilience, telemetry
from ...core.audit import sha256_of
from ...core.autonomy import DENIED, JUDGED, MONITOR
from ...core.draw import DrawRefused, complete, draw, next_sequence, unfinished
from ...core.entropy import EntropyUnavailable
from ...core.middleware import Confidence
from ...core.policy import Mode, Outcome, PolicyDecision, PolicyRequest
from ...core.staging import staging
from ...core.translation import TranslatorUnavailable, check_translation, text_key
from . import allocation as alloc
from . import checks, counterparties, drafting, scheduling_agent, screening, translation
from .agent import AGENT_ACTOR, AGENT_ID, build_agent, parse_result, send_form_b
from .models import (
    AdjournmentDecision,
    AdjournmentRequest,
    AdmissibilityDecision,
    AdmissibilityRequest,
    AllocationDecision,
    AllocationRequest,
    BookingDecision,
    BookingRequest,
    CompletenessResult,
    CompletenessStatus,
    Deficiency,
    Filing,
    GateDecision,
    GateRequest,
    HearingEvent,
    HearingRequest,
    Interest,
    MatterOutcome,
    MatterRef,
    OppositionEvent,
    OppositionRequest,
    OrderDecision,
    OrderRequest,
    Party,
    RectificationEvent,
    RectificationRequest,
    ResponsesEvent,
    ResponsesRequest,
    ScreeningDecision,
    ScreeningRequest,
    ServiceEvent,
    ServiceRequest,
    SignatureDecision,
    SignatureRequest,
    SlotAnswerEntry,
    Takeover,
)
from .rules import render_form_b, render_form_d, run_checklist
from .runtime import Runtime
from .scheduling import SchedulingConflict, Slot, candidates, resolve, still_free

CHECKPOINT_TYPES = (Filing, Party, Interest, MatterRef, GateRequest, GateDecision, MatterOutcome, CompletenessResult,
                    CompletenessStatus, Deficiency, RectificationRequest, RectificationEvent, SignatureRequest,
                    SignatureDecision, AllocationRequest, AllocationDecision, OrderRequest, OrderDecision,
                    ServiceRequest, ServiceEvent, OppositionRequest, OppositionEvent, AdmissibilityRequest,
                    AdmissibilityDecision, Takeover, ScreeningRequest, ScreeningDecision, ResponsesRequest,
                    ResponsesEvent, SlotAnswerEntry, BookingRequest, BookingDecision, HearingRequest, HearingEvent,
                    AdjournmentRequest, AdjournmentDecision)
checkpoints.register(*CHECKPOINT_TYPES)  # the only types a checkpoint can rebuild (core/checkpoints.py)
for _type in (*CHECKPOINT_TYPES, Decimal):
    register_checkpoint_type(_type)  # for checkpoints in Agent Framework's encoding, from older sessions

SYSTEM = {"kind": "system", "id": "supervisor", "role": "case supervisor"}
INTAKE = {"kind": "system", "id": "intake", "role": "e-filing"}
FORM_B_GATE = "form_b_approval"
RECTIFICATION = "rectification"
FORM_D_GATE = "form_d_signature"
ALLOCATION_GATE = "allocation_approval"
FORM_E_GATE = "form_e_signature"
FORM_G_GATE = "form_g_signature"
ADMISSIBILITY = "admissibility"
SCREENING = "screening"
SERVICE = "service"
OPPOSITION = "opposition"
REGISTRAR_GATE_ID = "registrar_gate"
WAIT_ID = "rectification_wait"
JUDGE_GATE_ID = "judge_gate"
ALLOCATION_ID = "allocation"
PRESIDENT_GATE_ID = "president_gate"
DRAFTING_ID = "order_drafting"
TRANSLATION_ID = "translation"
ADMISSIBILITY_GATE_ID = "admissibility_gate"
SCREENING_ID = screening.GATE_ID
ORDER_GATE_ID = "order_gate"
SERVICE_WAIT_ID = "service_wait"
OPPOSITION_WAIT_ID = "opposition_wait"
SCHEDULING_ID = scheduling_agent.AGENT_ID
RESPONSES = "hearing_responses"
BOOKING_GATE = "hearing_booking"
BOOKING_GATE_ID = "booking_gate"
HEARING = "hearing"
HEARING_WAIT_ID = "hearing_wait"
ADJOURNMENT_GATE = "adjournment_signature"
ADJOURNMENT_GATE_ID = "adjournment_gate"
SOLVER = {"kind": "system", "id": "scheduling_solver", "role": "constraint solver"}
PARTIES = ("claimant", "defendant")


def workflow_name(case_id: str) -> str:
    return f"matter-{case_id}"


def day(moment: str | datetime) -> str:
    """A court date in words, for notices and orders: 2 December 2026."""
    value = datetime.fromisoformat(moment) if isinstance(moment, str) else moment
    return f"{value.day} {value:%B %Y}"


def _flatten(value: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, Mapping):
            flat.update(_flatten(item, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = item
    return flat


def _changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, list[Any]]:
    before, after = _flatten(old), _flatten(new)
    return {key: [before.get(key), after.get(key)] for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)}


def _append(rt: Runtime, case_id: str, field: str, item: dict[str, Any]) -> None:
    rt.store.update(case_id, **{field: [*rt.store.get(case_id).get(field, []), item]})


def _decision_attributes(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Span attributes for a calibrated decision: outcome, probabilities, model and tokens, never the text."""
    values = {"gca.decision.outcome": entry.get("outcome"),
              "gca.decision.question_version": entry.get("question_version"),
              "gca.decision.model": entry.get("model") or entry.get("decider"),
              "gca.decision.probability": entry.get("probability"), "gca.decision.proposed": entry.get("proposed"),
              "gen_ai.usage.input_tokens": entry.get("input_tokens"),
              "gen_ai.usage.output_tokens": entry.get("output_tokens")}
    values.update({f"gca.decision.answer.{name}": p for name, p in (entry.get("answers") or {}).items()})
    return {key: value for key, value in values.items() if value is not None and value != []}


def _record_model_run(rt: Runtime, case_id: str, agent_id: str, response: Any, started: float,
                      model: str | None = None) -> dict[str, Any]:
    """Model, time and tokens of one agent run, for the case record and its audit event (WP-02)."""
    usage = response.usage_details or {}
    run = {"at": rt.clock().isoformat(), "agent": agent_id, "model": model or rt.model_id,
           "seconds": round(time.perf_counter() - started, 2),
           "input_tokens": usage.get("input_token_count"), "output_tokens": usage.get("output_token_count"),
           "total_tokens": usage.get("total_token_count")}
    _append(rt, case_id, "model_runs", run)
    return run


def _rectification_request(rt: Runtime, case_id: str, codes: list[str]) -> RectificationRequest:
    sent_at = rt.clock()
    deadline = sent_at + timedelta(days=rt.rules.rectification_days)
    return RectificationRequest(case_id=case_id, codes=sorted(codes), sent_at=sent_at.isoformat(),
                                deadline=deadline.isoformat())


def _monitor(rt: Runtime, case_id: str) -> None:
    """Let the autonomy monitor look at the evidence. A demotion takes effect from the next run (ADR-003)."""
    result = rt.governance.monitor(AGENT_ID)
    if not result:
        return
    if result["action"] == "change":
        summary = (f"The Filing Completeness agent was demoted from {result['from']} to {result['to']}, with no human "
                   f"action: {result['reason']}. It applies from the next run (policy {result['policy_version']}).")
    else:
        summary = (f"The evidence now supports promoting the Filing Completeness agent from {result['from']} to "
                   f"{result['to']}. Nothing changes until the {rt.governance.rules.governance_role.replace('_', ' ')} "
                   "approves it.")
    rt.audit.append(case_id, "autonomy.monitored", actor=MONITOR, decision=result["action"], versions=rt.versions(),
                    summary=summary, details={key: result.get(key) for key in (
                        "version", "proposal_id", "from", "to", "reason", "policy_version")})


def _judged(rt: Runtime, case_id: str, *, agreed: bool, basis: str, error: str | None = None) -> None:
    """A person judged the agent's latest result on this case: evidence for earned autonomy, recorded once."""
    record = rt.store.get(case_id)
    if not record.get("completeness") or record.get("completeness_judged"):
        return
    confidence = (record.get("confidence") or {}).get("value")
    rt.governance.record(agent_id=AGENT_ID, case_id=case_id, kind=JUDGED, agreed=agreed, error=error, basis=basis,
                         confidence=confidence, mode=rt.engine.mode_for(AGENT_ID), policy_version=rt.engine.version)
    rt.store.update(case_id, completeness_judged=True)
    rt.audit.append(case_id, "autonomy.outcome", actor=MONITOR, decision="agreed" if agreed else "overridden",
                    versions=rt.versions(),
                    summary=(f"Evidence for earned autonomy: {basis}, so the agent's result was "
                             f"{'agreed with' if agreed else 'overridden'}" + (f" ({error})." if error else ".")),
                    details={"agent": AGENT_ID, "basis": basis, "error": error, "confidence": confidence})
    _monitor(rt, case_id)


async def _needs_attention(rt: Runtime, ctx: WorkflowContext, case_id: str, reason: str,
                           actor: Mapping[str, str] = SYSTEM) -> None:
    """The exception route: anything the graph does not expect goes to a human, never to an improvising model."""
    rt.transition(case_id, rt.graph.exception_state, actor=actor, summary=f"Passed to a court official: {reason}.")
    await ctx.yield_output(MatterOutcome(case_id=case_id, state=rt.graph.exception_state, detail=reason,
                                         next_step="A registrar handles the matter"))


async def _run_agent(rt: Runtime, agent: Any, prompt: str, *, model: str | None = None, **options: Any) -> Any:
    """An agent's run, through the circuit breaker of the model it calls (core/resilience.py). The model client
    itself makes a failed call again when the failure may pass."""
    return await resilience.call(f"model:{model or rt.model_id}", lambda: agent.run(prompt, **options),
                                 retries=False)


async def _refer(rt: Runtime, ctx: WorkflowContext, case_id: str, codes: list[str], summary: str) -> None:
    """Ask a judge to decide on admissibility; the matter waits at the gate."""
    request = AdmissibilityRequest(case_id=case_id, codes=codes, summary=summary)
    rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                    summary="A judge was asked to decide whether the application is admissible.",
                    details={"gate": ADMISSIBILITY, "role": request.role, "codes": codes})
    await ctx.send_message(request, target_id=ADMISSIBILITY_GATE_ID)


def _inconsistency(result: CompletenessResult, reported: set[str], rule_codes: set[str], rt: Runtime) -> str | None:
    unknown = reported - set(rt.rules.codes)
    if unknown:
        return f"the agent used unknown codes {sorted(unknown)}"
    if not rule_codes <= reported:
        return f"the agent's answer dropped checklist findings {sorted(rule_codes - reported)}"
    if "X01" in reported and result.status is not CompletenessStatus.REFER_TO_JUDGE:
        return "a possible ground for rejection must go to a judge"
    if result.status is CompletenessStatus.COMPLETE and reported:
        return "the agent called the application complete but reported deficiencies"
    if result.status is CompletenessStatus.DEFICIENT and not reported:
        return "the agent called the application deficient without naming a deficiency"
    if result.status is CompletenessStatus.REFER_TO_JUDGE and "X01" not in reported:
        return "the agent referred the application to a judge without a ground"
    return None


class Intake(Executor):
    def __init__(self, rt: Runtime) -> None:
        super().__init__("intake")
        self.rt = rt

    @handler
    async def receive(self, filing: Filing, ctx: WorkflowContext[MatterRef]) -> None:
        rt = self.rt
        document = filing.model_dump(mode="json")
        rt.store.create(filing.filing_id, document, rt.graph.initial, received_at=rt.clock().isoformat())
        rt.audit.append(filing.filing_id, "transition", actor=SYSTEM, summary="The court received the application.",
                        to_state=rt.graph.initial, trigger="filing_received", inputs=document,
                        versions=rt.versions(), party_visible=True)
        await ctx.send_message(MatterRef(case_id=filing.filing_id), target_id=SCREENING_ID)

    @handler
    async def take_over(self, order: Takeover,
                        ctx: WorkflowContext[MatterRef | RectificationRequest | AdmissibilityRequest,
                                             MatterOutcome]) -> None:
        """A registrar takes over a matter passed to an official and records the outcome of their own check."""
        rt, case_id = self.rt, order.case_id
        record = rt.store.get(case_id)
        human = {"kind": "human", "id": order.by, "role": order.role}

        async def refuse(reason: str) -> None:
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"], detail=reason))

        def judge(status: str, codes: list[str]) -> None:
            """The registrar's own check is evidence about the agent's latest result, if it had one."""
            found = record.get("completeness") or {}
            if not found:
                return
            agent_codes = sorted({d["code"] for d in found.get("deficiencies", [])})
            agreed = found["status"] == status and (status != "deficient" or agent_codes == codes)
            error = None if agreed else ("false_complete" if found["status"] == "complete" else "wrong_proposal")
            _judged(rt, case_id, agreed=agreed, basis=f"a registrar's own check ({order.outcome})", error=error)

        if record["state"] != rt.graph.exception_state:
            await refuse("The matter was not passed to an official.")
            return
        if order.role != "registrar":
            await refuse("Only a registrar can take over a matter.")
            return
        allocated = any(a.get("status") == "approved" for a in record.get("allocations", []))
        if (order.outcome == "redraft") != allocated:
            await refuse("A redraft is possible only after allocation, and the other outcomes only before it.")
            return
        if order.outcome == "complete":
            judge("complete", [])
            rt.transition(case_id, "Checked", actor=human, approver=human,
                          summary="A registrar took over the matter and found the application complete.")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=ALLOCATION_ID)
        elif order.outcome == "form_b":
            codes = sorted(set(order.codes))
            if not codes or not set(codes) <= rt.rules.rectifiable:
                await refuse("Form B takes one or more rectifiable items, D01 to D07.")
                return
            judge("deficient", codes)
            rounds = len(record.get("rectifications", []))
            sent = send_form_b(rt, case_id, codes, actor=human, approver=human,
                               idempotency_key=f"{case_id}:form_b:official:{rounds}")
            rt.transition(case_id, "AwaitingRectification", actor=human, approver=human,
                          summary="A registrar took over the matter and sent a request to complete or rectify the "
                                  "application (Form B).")
            wait = _rectification_request(rt, case_id, codes)
            await ctx.yield_output(MatterOutcome(case_id=case_id, state="AwaitingRectification", notice_sent=sent,
                                                 detail=f"Form B sent for {', '.join(codes)}."))
            await ctx.send_message(wait, target_id=WAIT_ID)
        elif order.outcome == "refer":
            judge("refer_to_judge", ["X01"])
            rt.transition(case_id, "ReferredToJudge", actor=human, approver=human,
                          summary="A registrar took over the matter and referred it to a judge.")
            await _refer(rt, ctx, case_id, ["X01"], "Referred by a registrar.")
        else:
            rt.transition(case_id, "Allocated", actor=human, approver=human,
                          summary="A registrar took over the matter and asked for the order to be drafted again.")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=DRAFTING_ID)


def _update_screening(rt: Runtime, case_id: str, **fields: Any) -> None:
    screenings = rt.store.get(case_id).get("screenings", [])
    if screenings:
        screenings[-1].update(fields)
    rt.store.update(case_id, screenings=screenings)


class Screening(Executor):
    """The injection gate (ADR-013): a calibrated decision on every filing before any agent or engine reads it."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(SCREENING_ID)
        self.rt = rt

    @handler
    async def screen(self, ref: MatterRef, ctx: WorkflowContext[MatterRef]) -> None:
        rt, case_id, rules = self.rt, ref.case_id, self.rt.screening_rules
        document = rt.store.get(case_id)["document"]
        with telemetry.step("decision injection_gate", **{"gca.case_id": case_id}) as span:
            result = await screening.screen(rt, document)
            span.set_attributes(_decision_attributes(result))
        _append(rt, case_id, "screenings", result)
        outcome, probability = result["outcome"], result.get("probability")
        score = screening.percent(probability)
        summary = {
            screening.CLEAR: f"The injection gate screened the application: no text aimed at an AI ({score}).",
            screening.UNCERTAIN: f"The injection gate is unsure whether the application contains text aimed at an AI "
                                 f"({score}).",
            screening.LIKELY: f"The injection gate found text aimed at an AI in the application ({score}).",
            screening.UNAVAILABLE: f"The injection gate could not screen the application: {result.get('reason')}. "
                                   "The agents read it with consequential tools withheld.",
            screening.SKIPPED: "The injection gate was off for this run (evaluation harness).",
        }[outcome]
        rt.audit.append(case_id, "decision.made", actor=screening.GATE_ACTOR, inputs=document, decision=outcome,
                        versions=rt.versions(), summary=summary,
                        details={"gate": SCREENING, "question_version": rules.version, "decider": result["decider"],
                                 **{key: result.get(key) for key in ("model", "probability", "thresholds", "seconds",
                                                                     "input_tokens", "output_tokens", "reason")}})
        if outcome in (screening.CLEAR, screening.UNAVAILABLE, screening.SKIPPED):
            await ctx.send_message(MatterRef(case_id=case_id), target_id=TRANSLATION_ID)
            return
        request = ScreeningRequest(case_id=case_id, role=rules.reviewer_role, band=outcome, probability=probability,
                                   model=result.get("model") or result["decider"], question_version=rules.version)
        rt.audit.append(case_id, "security.held", actor=screening.GATE_ACTOR, versions=rt.versions(), decision="hold",
                        summary=f"The injection gate held the application before any agent read it ({score} that it "
                                "contains text aimed at an AI).",
                        details={"gate": SCREENING, "band": outcome, "probability": probability, "role": request.role})
        await ctx.request_info(request, ScreeningDecision)

    @response_handler
    async def reviewed(self, request: ScreeningRequest, decision: ScreeningDecision,
                       ctx: WorkflowContext[MatterRef, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        if record["state"] != "Received" or (record.get("screenings") or [{}])[-1].get("review"):
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="This decision was already applied."))
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(),
                        summary=f"A {decision.role} reviewed the application the injection gate held (decision: "
                                f"{decision.decision}).",
                        details={"gate": SCREENING, "band": request.band})
        # A likely injection keeps consequential tools withheld for the rest of the case, whoever handles it now.
        _update_screening(rt, case_id, withhold_tools=request.band == screening.LIKELY,
                          review={"decision": decision.decision, "by": decision.by, "role": decision.role,
                                  "at": rt.clock().isoformat(), "note": decision.note})
        if decision.role != request.role:
            await _needs_attention(rt, ctx, case_id, f"the decision came from '{decision.role}', not '{request.role}'")
            return
        if decision.decision == "handle":
            await _needs_attention(rt, ctx, case_id, "a registrar is checking the application", actor=human)
            return
        await ctx.send_message(MatterRef(case_id=case_id), target_id=TRANSLATION_ID)


def _may_translate(rt: Runtime, case_id: str) -> PolicyDecision:
    """The policy decision before the Translation agent translates anything, recorded with its version."""
    decision = rt.engine.evaluate(PolicyRequest(translation.AGENT_ID, "translate_text", case_id,
                                                {"case_id": case_id}))
    rt.audit.append(case_id, "policy.decision", actor=translation.AGENT_ACTOR, summary=decision.reason,
                    action_class=decision.action_class.value if decision.action_class else None,
                    decision=decision.outcome.value,
                    versions={**rt.versions(translation.AGENT_ID), "policy_version": decision.policy_version},
                    details={"tool": "translate_text"})
    return decision


def _request_translation(rt: Runtime, case_id: str, task: dict[str, Any], summary: str) -> None:
    """A translation task for a court translator (ADR-006). A task withdrawn earlier is reopened if the same text
    comes back, such as evidence the claimant changed and then restored."""
    tasks = rt.store.get(case_id).get("translation_tasks", [])
    existing = next((t for t in tasks if t["task_id"] == task["task_id"]), None)
    if existing is not None and existing["status"] != "superseded":
        return
    if existing is not None:
        existing.update({**task, "requested_at": rt.clock().isoformat()})
    else:
        tasks.append({**task, "requested_at": rt.clock().isoformat()})
    rt.store.update(case_id, translation_tasks=tasks)
    rt.audit.append(case_id, "translation.requested", actor=SYSTEM, versions=rt.versions(translation.AGENT_ID),
                    party_visible=True, summary=summary,
                    details={key: task.get(key) for key in ("task_id", "tier", "kind", "party", "language", "engine",
                                                            "original_hash", "blocked", "note")})


def _supersede_evidence(rt: Runtime, case_id: str, document: Mapping[str, Any]) -> None:
    """An open task to certify evidence the application no longer holds is withdrawn: the claimant corrected or
    removed it, or the application is now in the court's language. Certifying it would certify text not in the case."""
    evidence = str(document.get("evidence_description") or "")
    current = text_key(evidence) if evidence and translation.needs_translation(document) else None
    tasks = rt.store.get(case_id).get("translation_tasks", [])
    stale = [t for t in tasks if t["tier"] == 3 and t["status"] == "open" and t["original_hash"] != current]
    if not stale:
        return
    for task in stale:
        task["status"] = "superseded"
    rt.store.update(case_id, translation_tasks=tasks)
    rt.audit.append(case_id, "translation.superseded", actor=SYSTEM, versions=rt.versions(translation.AGENT_ID),
                    summary="The task to certify the evidence's translation was withdrawn: the claimant changed the "
                            "evidence description.", details={"task_ids": [t["task_id"] for t in stale]})


def _certified_review(rt: Runtime, case_id: str, document: Mapping[str, Any], copy: Mapping[str, Any] | None,
                      note: str | None = None) -> None:
    """Tier 3: the evidence description's translation counts as certified only once a court translator reviews it."""
    task = translation.evidence_task(case_id, document, copy, note)
    if task is None:
        return
    if task["blocked"] and not note:
        task["note"] = "the machine translation lost a number, a reference or a name, so it was withheld"
    review = f"reviews its machine translation (no draft: {task['note']})" if task["note"] else \
        "reviews its machine translation"
    _request_translation(rt, case_id, task, "Before the evidence is relied on, a court translator certifies its "
                                            f"Lithuanian translation, and {review} (ADR-006, tier 3).")


async def _machine_draft(rt: Runtime, case_id: str, task: Mapping[str, Any],
                         document: Mapping[str, Any]) -> dict[str, Any]:
    """The Translation agent's draft of a document served abroad, for the court translator; or why there is none."""
    if _may_translate(rt, case_id).outcome is Outcome.DENY:
        return {"note": "the Translation agent may not translate"}
    try:
        with telemetry.step("translate", **{"gca.case_id": case_id, "gca.translation.tier": 2}) as span:
            drafted = await translation.draft_translation(rt, task, translation.party_names(document))
            span.set_attributes({"gca.translation.engine": drafted["engine"],
                                 "gca.translation.characters": len(task["original"])})
    except TranslatorUnavailable as exc:
        return {"note": f"machine translation was unavailable ({exc})"}
    language = translation.LANGUAGE_NAMES.get(task["language"], task["language"])
    rt.audit.append(case_id, "translation.drafted", actor=translation.AGENT_ACTOR, action_class="TRANSFORM",
                    inputs=task["original"], outputs=drafted["draft"], versions=rt.versions(translation.AGENT_ID),
                    summary=f"An AI agent drafted a machine translation of the {task['document']} into {language} "
                            "for a court translator" + (": withheld, because a number, a reference or a name did "
                                                        "not survive it." if drafted["blocked"] else "."),
                    details={"task_id": task["task_id"], "engine": drafted["engine"], "language": task["language"],
                             "original_hash": task["original_hash"], "blocked": drafted["blocked"],
                             "checks": {check["name"]: check["ok"] for check in drafted["checks"]}})
    if drafted["blocked"]:
        drafted["note"] = "the machine draft lost a number, a reference or a name, so it was withheld"
    return drafted


async def _served_translations(rt: Runtime, case_id: str) -> None:
    """Tier 2: each document this run sent to a party abroad, in a language the party may not read, gets a
    translation task for a court translator, with a machine draft where the agent may make one. Nothing in the
    party's language is sent until the translator approves it (approve_translation); no autonomy level waives that."""
    run = staging(rt.store, case_id)
    if run is None or not run.outbox:
        return
    document = rt.store.get(case_id)["document"]
    for message, party, language in translation.served_abroad(document, run.outbox):
        task = translation.served_task(message, party, language)
        if any(t["task_id"] == task["task_id"] for t in rt.store.get(case_id).get("translation_tasks", [])):
            continue
        if language is None:
            country = str((document.get(party) or {}).get("country") or "").strip().upper() or "no country given"
            task["note"] = f"the court cannot tell which language the {party} is served in ({country})"
            target, how = "the language of the place of service", "chooses it and approves the translation"
        else:
            task.update(await _machine_draft(rt, case_id, task, document))
            target, how = translation.LANGUAGE_NAMES.get(language, language), "approves its translation"
        _request_translation(rt, case_id, task, (
            f"The {task['document']} goes to the {party} in {target} as well: a court translator {how} before it is "
            "sent. The original went at once and is authoritative (ADR-006, tier 2)."
            + (f" No machine draft: {task['note']}." if task.get("note") else "")))


class Translation(Executor):
    """Machine translation of the claimant's free text into a Lithuanian working copy (ADR-006, tier 1). The evidence
    description's translation then waits for a court translator to certify it (tier 3)."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(TRANSLATION_ID)
        self.rt = rt

    @handler
    async def translate(self, ref: MatterRef, ctx: WorkflowContext[MatterRef]) -> None:
        rt, case_id = self.rt, ref.case_id
        document = rt.store.get(case_id)["document"]
        _supersede_evidence(rt, case_id, document)
        if not translation.needs_translation(document):
            await ctx.send_message(MatterRef(case_id=case_id), target_id=AGENT_ID)
            return
        actor, versions = translation.AGENT_ACTOR, rt.versions(translation.AGENT_ID)
        decision = _may_translate(rt, case_id)
        if decision.outcome is Outcome.DENY:
            _certified_review(rt, case_id, document, None, f"the Translation agent may not translate "
                                                           f"({decision.reason})")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=AGENT_ID)
            return
        started = time.perf_counter()
        try:
            with telemetry.step("translate", **{"gca.case_id": case_id}) as span:
                result = await translation.translate_application(rt, document)
                span.set_attributes({"gca.translation.engine": result["engine"],
                                     "gca.translation.characters": result["characters"]})
        except TranslatorUnavailable as exc:
            rt.audit.append(case_id, "agent.unavailable", actor=SYSTEM, versions=versions,
                            summary=f"Machine translation was unavailable ({exc}). The registrar reads the original.")
            _certified_review(rt, case_id, document, None, f"machine translation was unavailable ({exc})")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=AGENT_ID)
            return
        result["seconds"] = round(time.perf_counter() - started, 2)
        rt.store.update(case_id, translation=result)
        rt.audit.append(case_id, "tool.call", actor=actor, summary="translate_text executed", action_class="TRANSFORM",
                        inputs={f: e["original"] for f, e in result["fields"].items()},
                        outputs={f: e["lt"] for f, e in result["fields"].items()}, versions=versions,
                        details={"tool": "translate_text", "engine": result["engine"],
                                 "characters": result["characters"]})
        detected = result["detected"] or ""
        language = translation.LANGUAGE_NAMES.get(detected, detected or "another language")
        details = {key: result[key] for key in ("engine", "glossary_version", "declared", "detected", "original_hash",
                                                "characters", "certified_review")}
        if result["blocked"]:
            rt.audit.append(case_id, "translation.withheld", actor=actor, versions=versions, details=details,
                            summary="The machine translation was withheld: a number, a reference or a name did not "
                                    "survive it. The registrar reads the original.")
        else:
            rt.transition(case_id, "Translated", actor=actor, details=details,
                          summary=f"An AI agent translated the claimant's free text from {language} into Lithuanian: "
                                  "a machine translation, as a working copy. The original is authoritative.")
        _certified_review(rt, case_id, document, result)
        await ctx.send_message(MatterRef(case_id=case_id), target_id=AGENT_ID)


class CompletenessCheck(Executor):
    """Agent node: the agent works inside the node; the node decides where the matter goes next."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(AGENT_ID)
        self.rt = rt

    @handler
    async def check(self, ref: MatterRef,
                    ctx: WorkflowContext[GateRequest | RectificationRequest | MatterRef | AdmissibilityRequest,
                                         MatterOutcome]) -> None:
        rt, case_id = self.rt, ref.case_id
        mode = rt.engine.mode_for(AGENT_ID)
        if mode is Mode.POST_REVIEW and screening.tools_withheld(rt.store.get(case_id)):
            # The injection gate withheld consequential tools for this case: the agent may propose, never act.
            rt = replace(rt, engine=rt.engine.with_mode(AGENT_ID, Mode.PRE_APPROVAL))
            mode = Mode.PRE_APPROVAL
        if mode is Mode.SUSPENDED:
            await _needs_attention(rt, ctx, case_id, "the Filing Completeness agent is suspended")
            return

        document = rt.store.get(case_id)["document"]
        rule_codes = {d.code for d in run_checklist(Filing.model_validate(document))}
        with telemetry.step("decision completeness_checks", **{"gca.case_id": case_id}) as span:
            check = await checks.run_checks(rt, document, rule_codes)
            span.set_attributes(_decision_attributes(check))
        _append(rt, case_id, "decision_checks", check)
        if check["outcome"] != checks.SETTLED:
            decision = check["outcome"] if check["outcome"] == checks.UNAVAILABLE else (
                "proposed" if check["proposed"] else "met")
            rt.audit.append(case_id, "decision.made", actor=checks.CHECK_ACTOR, decision=decision,
                            versions=rt.versions(), summary=checks.summary(check),
                            details={key: check.get(key) for key in (
                                "question_version", "decider", "model", "answers", "codes", "proposed",
                                "thresholds", "seconds", "input_tokens", "output_tokens", "reason")}
                            | {"check": checks.CHECK_ID})

        def confidence_of(tool: str, arguments: Mapping[str, Any]) -> Confidence:
            return Confidence(checks.confidence(check, arguments.get("deficiency_codes") or []), rt.check_rules.act)

        agent, guard = build_agent(rt, confidence=confidence_of)
        notices_before = sum(m["kind"] == "form_b_notice" for m in rt.store.outbox(case_id))
        started = time.perf_counter()
        try:
            response = await _run_agent(
                rt, agent, f"Case ID: {case_id}\nCheck this application for a European Payment Order for completeness.",
                function_invocation_kwargs={"case_id": case_id},
            )
        except Exception as exc:
            await _needs_attention(rt, ctx, case_id, f"the model service failed ({resilience.cause(exc)})")
            return
        model_run = _record_model_run(rt, case_id, AGENT_ID, response, started)
        denials = guard.denials.get(case_id, 0)
        if denials:
            rt.governance.record(agent_id=AGENT_ID, case_id=case_id, kind=DENIED, count=denials,
                                 basis="out-of-policy calls blocked by the middleware",
                                 mode=rt.engine.mode_for(AGENT_ID), policy_version=rt.engine.version)
            _monitor(rt, case_id)
        if denials >= rt.deny_threshold:
            await _needs_attention(rt, ctx, case_id, f"{denials} out-of-policy actions by the agent were blocked")
            return
        try:
            result = parse_result(response.text, case_id)
        except ValueError as exc:
            await _needs_attention(rt, ctx, case_id, f"the agent's answer could not be used ({exc})")
            return

        reported = {d.code for d in result.deficiencies}
        problem = _inconsistency(result, reported, rule_codes, rt)
        if problem:
            await _needs_attention(rt, ctx, case_id, problem)
            return

        value = checks.confidence(check, reported)
        assessment = {"value": value, "act": rt.check_rules.act, "codes": sorted(reported),
                      "notes": checks.disagreements(check, reported)}
        rt.store.update(case_id, completeness=result.model_dump(mode="json"), confidence=assessment,
                        completeness_judged=False)
        rt.transition(case_id, "Checked", actor=AGENT_ACTOR, outputs=result.model_dump(mode="json"),
                      summary="An AI agent checked the application for completeness.",
                      details={"model_run": model_run, "confidence": assessment})
        if result.status is CompletenessStatus.COMPLETE:
            if value is not None and value < rt.check_rules.act:
                # A false "complete" is the error that matters most (§8): the least certain go to a person first.
                await _needs_attention(rt, ctx, case_id, f"the agent found the application complete, but the decision "
                                                         f"check doubts it (confidence {screening.percent(value)}); a "
                                                         "registrar checks the application")
                return
            await ctx.send_message(MatterRef(case_id=case_id), target_id=ALLOCATION_ID)
            return
        if result.status is CompletenessStatus.REFER_TO_JUDGE:
            rt.transition(case_id, "ReferredToJudge", actor=AGENT_ACTOR,
                          summary="The application was referred to a judge: it may not be a cross-border case.")
            await _refer(rt, ctx, case_id, sorted(reported), result.summary)
            return

        codes = sorted(reported)
        rt.transition(case_id, "Deficient", actor=AGENT_ACTOR,
                      summary=f"The application needs completion or rectification ({len(codes)} item(s)).")
        if mode is Mode.SHADOW:
            await _needs_attention(rt, ctx, case_id, "shadow mode: a registrar checks the application, and the agent's "
                                                     "proposal is kept for comparison")
            return
        if mode is Mode.POST_REVIEW:
            sent = [m for m in rt.store.outbox(case_id) if m["kind"] == "form_b_notice"]
            if len(sent) > notices_before:
                rt.transition(case_id, "AwaitingRectification", actor=AGENT_ACTOR,
                              summary="An AI agent sent a request to complete or rectify the application (Form B). "
                                      "A registrar will review it.")
                wait = _rectification_request(rt, case_id, sent[-1]["payload"]["codes"])
                await ctx.yield_output(MatterOutcome(case_id=case_id, state="AwaitingRectification", notice_sent=True,
                                                     detail=f"Form B sent for {', '.join(codes)}; registrar review "
                                                            "pending.",
                                                     next_step=f"The claimant has until {day(wait.deadline)} to "
                                                               "complete or rectify the application"))
                await ctx.send_message(wait, target_id=WAIT_ID)
                return
            if not rt.store.proposals(case_id, tool="send_form_b_notice", status="pending_approval"):
                await _needs_attention(rt, ctx, case_id, "the agent found deficiencies but sent no Form B")
                return
            # The per-case confidence withheld the send: the proposal waits for a registrar, as in pre-approval.

        pending = rt.store.proposals(case_id, tool="send_form_b_notice", status="pending_approval")
        if not pending or sorted(pending[-1]["arguments"].get("deficiency_codes") or []) != codes:
            await _needs_attention(rt, ctx, case_id, "the agent's Form B proposal does not match its findings")
            return
        role = rt.engine.policies[AGENT_ID].approver_role or "registrar"
        court = rt.store.get(case_id)["document"]["court"]
        request = GateRequest(
            case_id=case_id, gate=FORM_B_GATE, role=role, proposal_id=pending[-1]["proposal_id"],
            deficiency_codes=codes, summary=result.summary, security_events=denials, confidence=value,
            notice_preview=render_form_b(rt.form_b_template, case_id=case_id, court=court, codes=codes, rules=rt.rules),
        )
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary=f"A {role} was asked to approve a request to complete or rectify the application.",
                        details={"gate": FORM_B_GATE, "proposal_id": request.proposal_id, "role": role,
                                 "security_events": denials})
        await ctx.send_message(request, target_id=REGISTRAR_GATE_ID)


class RegistrarGate(Executor):
    """Human gate: waits, without compute, for a decision from the approver role."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(REGISTRAR_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: GateRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, GateDecision)

    @response_handler
    async def decided(self, request: GateRequest, decision: GateDecision,
                      ctx: WorkflowContext[RectificationRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        if rt.store.get(case_id)["state"] != "Deficient":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=rt.store.get(case_id)["state"],
                                                 detail="This decision was already applied."))
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(), party_visible=True,
                        summary=f"A {decision.role} reviewed the proposed request (decision: {decision.decision}).",
                        details={"gate": request.gate, "proposal_id": request.proposal_id})
        if decision.role != request.role:
            rt.store.set_proposal_status(case_id, request.proposal_id, "rejected")
            await _needs_attention(rt, ctx, case_id, f"the decision came from '{decision.role}', not '{request.role}'")
            return
        agreed = decision.decision == "approve" or (decision.decision == "amend" and
                                                    sorted(decision.amended_codes or []) == request.deficiency_codes)
        _judged(rt, case_id, agreed=agreed, basis=f"the registrar's decision ({decision.decision})",
                error=None if agreed else "wrong_proposal")
        if decision.decision == "reject":
            rt.store.set_proposal_status(case_id, request.proposal_id, "rejected")
            await _needs_attention(rt, ctx, case_id, "the registrar rejected the proposal and handles the application",
                                   actor=human)
            return

        codes = sorted(decision.amended_codes or []) if decision.decision == "amend" else request.deficiency_codes
        check = rt.engine.evaluate(PolicyRequest(AGENT_ID, "send_form_b_notice", case_id,
                                                 {"case_id": case_id, "deficiency_codes": codes}))
        if check.outcome is Outcome.DENY:
            rt.store.set_proposal_status(case_id, request.proposal_id, "rejected")
            await _needs_attention(rt, ctx, case_id, f"the approved request is not allowed: {check.reason}")
            return
        sent = send_form_b(rt, case_id, codes, actor=SYSTEM, approver=human,
                           idempotency_key=f"{case_id}:form_b:{request.proposal_id}")
        rt.store.set_proposal_status(case_id, request.proposal_id,
                                     "approved" if decision.decision == "approve" else "amended")
        rt.transition(case_id, "AwaitingRectification", actor=human, approver=human,
                      summary="A registrar approved the request to complete or rectify the application (Form B).")
        wait = _rectification_request(rt, case_id, codes)
        await ctx.yield_output(MatterOutcome(
            case_id=case_id, state="AwaitingRectification", notice_sent=sent,
            detail=f"Form B sent for {', '.join(codes)}.",
            next_step=f"The claimant has until {day(wait.deadline)} to complete or rectify the application"))
        await ctx.send_message(wait, target_id=WAIT_ID)


class RectificationWait(Executor):
    """Event and timer wait (ADR-001). Holds no compute until the claimant replies or the time limit passes."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(WAIT_ID)
        self.rt = rt

    @handler
    async def wait(self, request: RectificationRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, RectificationEvent)

    @response_handler
    async def resumed(self, request: RectificationRequest, event: RectificationEvent,
                      ctx: WorkflowContext[MatterRef | SignatureRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        state = rt.store.get(case_id)["state"]
        if state != "AwaitingRectification":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This event was already applied."))
        elif event.kind == "rectified":
            await self._rectified(event.document, ctx, case_id)
        elif rt.clock() < datetime.fromisoformat(request.deadline):
            await ctx.request_info(request, RectificationEvent)  # too early: the claimant still has time
        else:
            await self._time_limit_passed(request, ctx)

    async def _rectified(self, document: Filing | None, ctx: WorkflowContext, case_id: str) -> None:
        rt = self.rt
        if document is None or document.filing_id != case_id:
            await _needs_attention(rt, ctx, case_id, "the reply to Form B is not an application for this case")
            return
        new = document.model_dump(mode="json")
        changes = _changes(rt.store.get(case_id)["document"], new)
        _append(rt, case_id, "rectifications", {"at": rt.clock().isoformat(), "changes": changes})
        rt.store.update(case_id, document=new, completeness=None)
        rt.transition(case_id, "Received", actor=INTAKE, outputs=new, details={"changed_fields": sorted(changes)},
                      summary="The court received the completed or rectified application.")
        await ctx.send_message(MatterRef(case_id=case_id), target_id=SCREENING_ID)

    async def _time_limit_passed(self, request: RectificationRequest, ctx: WorkflowContext) -> None:
        rt, case_id = self.rt, request.case_id
        draft_id = f"draft-{uuid.uuid4().hex[:12]}"
        draft = render_form_d(rt.templates["form_d_rejection"], case_id=case_id, codes=request.codes, rules=rt.rules,
                              court=rt.store.get(case_id)["document"]["court"], form_b_date=day(request.sent_at))
        _append(rt, case_id, "drafts", {"draft_id": draft_id, "order": "Form D", "text": draft,
                                        "status": "awaiting_signature", "created": rt.clock().isoformat()})
        rt.transition(case_id, "RejectionDrafted", actor=SYSTEM, outputs={"draft": draft},
                      summary="The time limit passed without a reply. The court system drafted a rejection "
                              "(Form D) from the case record.")
        signature = SignatureRequest(case_id=case_id, draft_id=draft_id, draft=draft, codes=request.codes,
                                     summary=f"No reply to the Form B request of {day(request.sent_at)} "
                                             f"by {day(request.deadline)}.")
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="A judge was asked to sign the rejection (Form D).",
                        details={"gate": FORM_D_GATE, "draft_id": draft_id, "role": signature.role})
        await ctx.send_message(signature, target_id=JUDGE_GATE_ID)


def _set_draft(rt: Runtime, case_id: str, draft_id: str, **fields: Any) -> None:
    drafts = rt.store.get(case_id).get("drafts", [])
    for draft in drafts:
        if draft["draft_id"] == draft_id:
            draft.update(fields)
    rt.store.update(case_id, drafts=drafts)


@dataclass(frozen=True)
class SignedOrder:
    """What signing an order drafted by code does: the state it needs and leads to, and what is sent."""

    order: str
    noun: str
    source_state: str
    target_state: str
    outbox_kind: str
    signed: str
    sent: str
    next_step: str


SIGNED_ORDERS = {
    FORM_D_GATE: SignedOrder("Form D", "rejection", "RejectionDrafted", "Rejected", "form_d_rejection",
                             "A judge signed the rejection of the application (Form D).",
                             "The signed rejection (Form D) was sent to the claimant.",
                             "None: the procedure has ended. The claimant may make a new application (Article 11(3))"),
    FORM_G_GATE: SignedOrder("Form G", "declaration of enforceability", "Served", "Enforceable",
                             "form_g_enforceability",
                             "A judge signed the declaration of enforceability (Form G).",
                             "The declaration of enforceability (Form G) was sent to the claimant.",
                             "The claimant can have the order enforced in any Member State (Article 19)"),
}


class JudgeGate(Executor):
    """Human gate for orders drafted by code (Forms D and G). Only a judge signs: no agent holds a signing tool."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(JUDGE_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: SignatureRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, SignatureDecision)

    @response_handler
    async def decided(self, request: SignatureRequest, decision: SignatureDecision,
                      ctx: WorkflowContext[None, MatterOutcome]) -> None:
        rt, case_id, kind = self.rt, request.case_id, SIGNED_ORDERS[request.gate]
        state = rt.store.get(case_id)["state"]
        if state != kind.source_state:
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This decision was already applied."))
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(), party_visible=True,
                        summary=f"A {decision.role} reviewed the draft {kind.noun} (decision: {decision.decision}).",
                        details={"gate": request.gate, "draft_id": request.draft_id})
        assigned = rt.store.get(case_id).get("judge")
        if decision.role != request.role or (assigned and decision.by != assigned):
            _set_draft(rt, case_id, request.draft_id, status="not_signed")
            source = (f"'{decision.role}', not '{request.role}'" if decision.role != request.role else
                      f"{decision.by}, not the judge assigned to the case ({assigned})")
            await _needs_attention(rt, ctx, case_id, f"the decision came from {source}")
            return
        if decision.decision == "decline":
            _set_draft(rt, case_id, request.draft_id, status="declined")
            await _needs_attention(rt, ctx, case_id, f"the judge did not sign the {kind.noun}", actor=human)
            return

        signed_at = rt.clock().isoformat()
        # A stand-in for a qualified electronic signature: a receipt binding the text, the judge and the time.
        receipt = sha256_of({"draft_id": request.draft_id, "draft": request.draft, "signed_by": decision.by,
                             "signed_at": signed_at})
        _set_draft(rt, case_id, request.draft_id, status="signed", signed_by=decision.by, signed_at=signed_at,
                   signature_receipt=receipt)
        rt.transition(case_id, kind.target_state, actor=human, approver=human, summary=kind.signed,
                      details={"draft_id": request.draft_id, "signature_receipt": receipt})
        text = f"{request.draft.rstrip()}\n\nSigned by a judge on {day(signed_at)}. Signature receipt {receipt[:16]}.\n"
        sent = rt.store.send(case_id, kind.outbox_kind,
                             {"to": "claimant", "codes": request.codes, "text": text, "signature_receipt": receipt},
                             idempotency_key=f"{case_id}:{kind.outbox_kind}:{request.draft_id}")
        if sent:
            rt.audit.append(case_id, "notice.sent", actor=SYSTEM, approver=human, action_class="ACT",
                            summary=kind.sent, outputs={"text": text}, versions=rt.versions(), party_visible=True,
                            details={"order": kind.order, "draft_id": request.draft_id})
        await ctx.yield_output(MatterOutcome(case_id=case_id, state=kind.target_state, notice_sent=sent,
                                             detail=kind.signed, next_step=kind.next_step))


def _update_allocation(rt: Runtime, case_id: str, sequence: int, **fields: Any) -> None:
    allocations = rt.store.get(case_id).get("allocations", [])
    for allocation in allocations:
        if allocation["sequence"] == sequence:
            allocation.update(fields)
    rt.store.update(case_id, allocations=allocations)


class Allocation(Executor):
    """The draw service selects a judge (ADR-004); the Allocation agent explains the result and proposes it."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(ALLOCATION_ID)
        self.rt = rt

    async def _draw(self, case_id: str, pool: list[dict[str, Any]], context: dict[str, Any]) -> dict[str, Any]:
        """Draw with the configured source; if it fails, record that in the ledger and fall back to the witness.

        A commitment a dead worker left (core/draw.py `unfinished`) is completed first, never replaced.
        """
        rt = self.rt
        recorded = [a["sequence"] for a in rt.store.get(case_id).get("allocations", [])]
        left = unfinished(rt.ledger, case_id, recorded)
        if left is not None:
            body = left["body"]
            try:
                return await complete(rt.ledger, rt.entropy_sources[body["source"]], left, pool)
            except (EntropyUnavailable, DrawRefused) as exc:
                rt.ledger.append("draw.abandoned", {"subject": case_id, "sequence": body["sequence"],
                                                    "source": body["source"], "reason": str(exc)},
                                 unique=("subject", "sequence", "source"))
        sources = [rt.entropy] if rt.entropy is rt.witness else [rt.entropy, rt.witness]
        error: EntropyUnavailable | None = None
        for source in sources:
            sequence = next_sequence(rt.ledger, case_id)
            try:
                return await draw(rt.ledger, source, subject=case_id, sequence=sequence, pool=pool, context=context)
            except EntropyUnavailable as exc:
                rt.ledger.append("draw.abandoned", {"subject": case_id, "sequence": sequence, "source": source.name,
                                                    "reason": str(exc)}, unique=("subject", "sequence", "source"))
                error = exc
        raise error or EntropyUnavailable("no source of randomness")

    async def _explain(self, case_id: str, bundle: dict[str, Any],
                       ctx: WorkflowContext) -> tuple[str, str, str | None] | None:
        """The agent's explanation and proposal, or a template one. None when the matter went to an official."""
        rt = self.rt
        facts = alloc.result_facts(rt.store.get(case_id)["allocations"][-1])
        mode = rt.engine.mode_for(alloc.AGENT_ID)
        if mode is Mode.SUSPENDED:
            return alloc.template_explanation(facts), "template", None
        agent, guard = alloc.build_agent(rt)
        before = len(rt.store.proposals(case_id, tool="propose_allocation"))
        started = time.perf_counter()
        try:
            response = await _run_agent(rt, agent, f"Case ID: {case_id}\nExplain the allocation draw and propose its "
                                        "result to the court president.",
                                        function_invocation_kwargs={"case_id": case_id})
        except Exception as exc:
            rt.audit.append(case_id, "agent.unavailable", actor=SYSTEM, versions=rt.versions(alloc.AGENT_ID),
                            summary=f"The Allocation agent was unavailable ({resilience.cause(exc)}); the court "
                                    "system wrote the explanation from a template.")
            return alloc.template_explanation(facts), "template", None
        _record_model_run(rt, case_id, alloc.AGENT_ID, response, started)
        if guard.denials.get(case_id, 0) >= rt.deny_threshold:
            await _needs_attention(rt, ctx, case_id, "repeated out-of-policy actions by the Allocation agent")
            return None
        proposals = rt.store.proposals(case_id, tool="propose_allocation")[before:]
        try:
            answer = alloc.parse_answer(response.text, case_id)
        except ValueError:
            answer = None
        named = {p["arguments"].get("judge_id") for p in proposals} | ({answer.judge_id} if answer else set())
        if named - {bundle["outcome"]}:
            await _needs_attention(rt, ctx, case_id, "the Allocation agent proposed a judge the draw did not select")
            return None
        if answer is None or mode is Mode.SHADOW:
            return alloc.template_explanation(facts), "template", None
        return answer.explanation, "model", proposals[-1]["proposal_id"] if proposals else None

    @handler
    async def allocate(self, ref: MatterRef, ctx: WorkflowContext[AllocationRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, ref.case_id
        record = rt.store.get(case_id)
        rejected = {a["judge_id"]: a["ground"] for a in record.get("allocations", []) if a.get("status") == "rejected"}
        pool, rows = alloc.eligibility(rt.roster, rt.allocation_rules, record["document"], case_id, rt.clock().date(),
                                       rejected)
        if not pool:
            await _needs_attention(rt, ctx, case_id, "no judge is eligible to hear the case")
            return
        context = {"rules_version": rt.allocation_rules.version, "roster_snapshot": rt.roster["snapshot"],
                   "roster_hash": sha256_of(rt.roster), "court_date": rt.clock().date().isoformat()}
        try:
            bundle = await self._draw(case_id, pool, context)
        except EntropyUnavailable as exc:
            await _needs_attention(rt, ctx, case_id, f"the draw could not get its randomness ({exc})")
            return
        entropy = bundle["entropy"]
        _append(rt, case_id, "allocations", {
            "sequence": bundle["sequence"], "judge_id": bundle["outcome"],
            "label": alloc.judge_label(bundle["outcome"]), "status": "drawn", "at": rt.clock().isoformat(),
            "bundle": bundle, "pool": pool, "eligibility": rows})
        rt.audit.append(case_id, "allocation.drawn", actor=alloc.DRAW_SERVICE, versions=rt.versions(alloc.AGENT_ID),
                        party_visible=True, outputs=bundle,
                        summary=f"A judge was selected by a verifiable random draw among {bundle['pool_size']} "
                                f"eligible judges ({entropy['source']} round {entropy['round']}).",
                        details={"sequence": bundle["sequence"], "judge_id": bundle["outcome"],
                                 "pool_size": bundle["pool_size"], "entropy_source": entropy["source"],
                                 "entropy_round": entropy["round"], "commit_seq": bundle["commit"]["seq"],
                                 "reveal_seq": bundle["reveal"]["seq"]})
        explained = await self._explain(case_id, bundle, ctx)
        if explained is None:
            return
        explanation, source, proposal_id = explained
        _update_allocation(rt, case_id, bundle["sequence"], explanation=explanation, explanation_source=source)
        label = alloc.judge_label(bundle["outcome"])
        rt.transition(case_id, "AllocationProposed", actor=alloc.AGENT_ACTOR if source == "model" else SYSTEM,
                      summary=f"{label} was proposed to hear the case, with a proof of the draw.",
                      details={"sequence": bundle["sequence"], "judge_id": bundle["outcome"],
                               "explanation_source": source})
        facts = alloc.result_facts(rt.store.get(case_id)["allocations"][-1])
        request = AllocationRequest(
            case_id=case_id, sequence=bundle["sequence"], judge_id=bundle["outcome"], judge_label=label,
            explanation=explanation, explanation_source=source, proposal_id=proposal_id,
            pool_size=bundle["pool_size"], chance_percent=facts["chance_percent"], entropy_source=entropy["source"],
            entropy_round=entropy["round"])
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="The court president was asked to approve the allocation.",
                        details={"gate": ALLOCATION_GATE, "role": request.role, "sequence": request.sequence,
                                 "proposal_id": proposal_id})
        await ctx.send_message(request, target_id=PRESIDENT_GATE_ID)


class PresidentGate(Executor):
    """Human gate: the court president approves, or rejects on a closed-list ground and a new draw follows."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(PRESIDENT_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: AllocationRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, AllocationDecision)

    @response_handler
    async def decided(self, request: AllocationRequest, decision: AllocationDecision,
                      ctx: WorkflowContext[MatterRef, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        state = rt.store.get(case_id)["state"]
        if state != "AllocationProposed":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This decision was already applied."))
            return
        if decision.decision == "reject" and decision.ground is None and decision.role == request.role:
            await ctx.request_info(request, AllocationDecision)  # a rejection needs a ground from the closed list
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        grounds = rt.allocation_rules.grounds
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(), party_visible=True,
                        summary=f"The court president reviewed the proposed allocation (decision: "
                                f"{decision.decision}).",
                        details={"gate": request.gate, "sequence": request.sequence, "ground": decision.ground})
        if decision.role != request.role:
            await _needs_attention(rt, ctx, case_id, f"the decision came from '{decision.role}', not '{request.role}'")
            return
        body = {"subject": case_id, "sequence": request.sequence, "judge_id": request.judge_id, "by": decision.by}
        if decision.decision == "approve":
            written = rt.ledger.append("allocation.approved", body, unique=("subject", "sequence"))
            _update_allocation(rt, case_id, request.sequence, status="approved", decided_by=decision.by,
                               decided_at=rt.clock().isoformat(), ledger_seq=written["seq"])
            rt.store.update(case_id, judge=request.judge_id)
            rt.transition(case_id, "Allocated", actor=human, approver=human,
                          summary=f"The court president approved the allocation to {request.judge_label}.",
                          details={"sequence": request.sequence, "judge_id": request.judge_id,
                                   "ledger_seq": written["seq"]})
            await ctx.send_message(MatterRef(case_id=case_id), target_id=DRAFTING_ID)
            return
        written = rt.ledger.append("allocation.rejected", {**body, "ground": decision.ground},
                                   unique=("subject", "sequence"))
        _update_allocation(rt, case_id, request.sequence, status="rejected", ground=decision.ground,
                           decided_by=decision.by, decided_at=rt.clock().isoformat(), ledger_seq=written["seq"])
        rt.transition(case_id, "Checked", actor=human, approver=human,
                      summary=f"The court president rejected the allocation ({grounds[decision.ground].lower()}). "
                              "A new draw excludes that judge.",
                      details={"sequence": request.sequence, "ground": decision.ground, "ledger_seq": written["seq"]})
        await ctx.send_message(MatterRef(case_id=case_id), target_id=ALLOCATION_ID)


def _sentences(text: str) -> list[str]:
    return [part for part in re.split(r"(?<=[.;:])\s+", text.strip()) if part]


class OrderDrafting(Executor):
    """Agent node with a bounded reflection loop (ADR-007): draft, verify, critique, and revise at most twice."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(DRAFTING_ID)
        self.rt = rt

    async def _critique(self, case_id: str, document: dict[str, Any], answer: drafting.DraftAnswer) -> list[str]:
        rt = self.rt
        started = time.perf_counter()
        try:
            response = await _run_agent(rt, drafting.build_critic(rt), drafting.critic_prompt(document, answer),
                                        model=rt.critic_model_id)
        except Exception as exc:
            return [f"the critic was unavailable ({resilience.cause(exc)})"]
        _record_model_run(rt, case_id, drafting.CRITIC_ID, response, started, model=rt.critic_model_id)
        return drafting.parse_issues(response.text)

    @handler
    async def draft(self, ref: MatterRef, ctx: WorkflowContext[OrderRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, ref.case_id
        if rt.engine.mode_for(drafting.AGENT_ID) is Mode.SUSPENDED:
            await _needs_attention(rt, ctx, case_id, "the Order Drafting agent is suspended: the judge drafts "
                                                     "the order")
            return
        record = rt.store.get(case_id)
        document = record["document"]
        missing = drafting.missing_for_order(document)
        if missing:
            await _needs_attention(rt, ctx, case_id, f"the application lacks {', '.join(missing)}, which the order "
                                                     "states; an official completes the file before it is drafted")
            return
        agent, guard = drafting.build_agent(rt)
        issues: list[str] = []
        answer: drafting.DraftAnswer | None = None
        checks: list[dict[str, Any]] = []
        for attempt in range(1, drafting.MAX_REVISIONS + 2):
            prompt = f"Case ID: {case_id}\nDraft the description of the claim for the European order for payment."
            if issues:
                prompt += "\nA review of your previous draft found these issues. Fix every one of them:\n"
                prompt += "\n".join(f"- {issue}" for issue in issues)
            started = time.perf_counter()
            try:
                response = await _run_agent(rt, agent, prompt, function_invocation_kwargs={"case_id": case_id})
            except Exception as exc:
                await _needs_attention(rt, ctx, case_id, f"the model service failed ({resilience.cause(exc)})")
                return
            _record_model_run(rt, case_id, drafting.AGENT_ID, response, started)
            if guard.denials.get(case_id, 0) >= rt.deny_threshold:
                await _needs_attention(rt, ctx, case_id, "repeated out-of-policy actions by the Order Drafting agent")
                return
            try:
                answer = drafting.parse_answer(response.text, case_id)
            except ValueError as exc:
                answer, checks, issues = None, [], [str(exc)]
            else:
                checks = drafting.verify_draft(answer, document, rt.order_rules)
                issues = [f"{check['name']}: {check['detail']}" for check in checks if not check["ok"]]
                if not issues:
                    issues = await self._critique(case_id, document, answer)
            rt.audit.append(case_id, "draft.reviewed", actor=SYSTEM, versions=rt.versions(drafting.AGENT_ID),
                            summary=f"Draft {attempt} of the order was checked: "
                                    + (f"{len(issues)} issue(s) found." if issues else "no issues found."),
                            details={"round": attempt, "issues": issues, "critic_model": rt.critic_model_id})
            if not issues:
                break
        if issues or answer is None:
            await _needs_attention(rt, ctx, case_id, f"the draft order still had {len(issues)} issue(s) after "
                                                     f"{drafting.MAX_REVISIONS} revisions")
            return

        prefilled = drafting.prefill(record, rt.order_rules, rt.clock().date())
        text = drafting.render_order(rt.templates["form_e_order"], prefilled, answer.claim_summary.text,
                                     answer.citations, rt.order_rules, draft=True)
        draft_id = f"draft-{uuid.uuid4().hex[:12]}"
        fields = drafting.order_fields(prefilled, answer, rt.order_rules)
        _append(rt, case_id, "drafts", {
            "draft_id": draft_id, "order": "Form E", "text": text, "status": "awaiting_signature",
            "created": rt.clock().isoformat(), "prefilled": prefilled, "claim_summary": answer.claim_summary.text,
            "sources": answer.claim_summary.sources, "citations": answer.citations, "checks": checks,
            "fields": fields, "critic_model": rt.critic_model_id, "rounds": attempt})
        rt.transition(case_id, "OrderDrafted", actor=drafting.AGENT_ACTOR, outputs={"draft": text},
                      summary="An AI agent drafted the order for payment (Form E) for the judge's signature.",
                      details={"draft_id": draft_id, "rounds": attempt, "critic_model": rt.critic_model_id})
        request = OrderRequest(
            case_id=case_id, judge_id=record["judge"], draft_id=draft_id, draft=text, fields=fields,
            claim_summary=answer.claim_summary.text, citations=answer.citations, checks=checks,
            critic_model=rt.critic_model_id, rounds=attempt)
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="The judge assigned to the case was asked to review and sign the order for payment "
                                "(Form E).",
                        details={"gate": FORM_E_GATE, "draft_id": draft_id, "role": "judge",
                                 "judge_id": record["judge"]})
        await ctx.send_message(request, target_id=ORDER_GATE_ID)


class OrderGate(Executor):
    """Human gate for the order: only the judge assigned to the case signs, after confirming each critical field."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(ORDER_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: OrderRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, OrderDecision)

    @response_handler
    async def decided(self, request: OrderRequest, decision: OrderDecision,
                      ctx: WorkflowContext[ServiceRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        state = rt.store.get(case_id)["state"]
        if state != "OrderDrafted":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This decision was already applied."))
            return
        critical = {field["key"] for field in request.fields if field["critical"]}
        if decision.decision == "sign" and not critical <= set(decision.confirmed):
            await ctx.request_info(request, OrderDecision)  # every critical field needs an explicit confirmation
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(), party_visible=True,
                        summary=f"A {decision.role} reviewed the draft order for payment (decision: "
                                f"{decision.decision}).",
                        details={"gate": request.gate, "draft_id": request.draft_id,
                                 "confirmed": sorted(decision.confirmed)})
        if decision.role != request.role or decision.by != request.judge_id:
            _set_draft(rt, case_id, request.draft_id, status="not_signed")
            await _needs_attention(rt, ctx, case_id, f"only the judge assigned to the case ({request.judge_id}) can "
                                                     f"sign the order, not {decision.by} ({decision.role})")
            return
        if decision.decision == "decline":
            _set_draft(rt, case_id, request.draft_id, status="declined")
            await _needs_attention(rt, ctx, case_id, "the judge declined to sign the draft order", actor=human)
            return

        summary = (decision.claim_summary or request.claim_summary).strip()
        edited = summary != request.claim_summary.strip()
        if edited:
            diff = "\n".join(difflib.unified_diff(_sentences(request.claim_summary), _sentences(summary), "agent",
                                                  "judge", lineterm="", n=0))
            rt.audit.append(case_id, "draft.edited", actor=human, versions=rt.versions(), inputs=request.claim_summary,
                            outputs=summary, summary="The judge edited the description of the claim before signing.",
                            details={"draft_id": request.draft_id, "diff": diff})
        draft = next(d for d in rt.store.get(case_id).get("drafts", []) if d["draft_id"] == request.draft_id)
        signed_at = rt.clock().isoformat()
        text = drafting.render_order(rt.templates["form_e_order"], draft["prefilled"], summary, request.citations,
                                     rt.order_rules, draft=False)
        receipt = sha256_of({"draft_id": request.draft_id, "text": text, "signed_by": decision.by,
                             "signed_at": signed_at})
        text = (f"{text.rstrip()}\n\nSigned by {alloc.judge_label(decision.by)} on {day(signed_at)}. "
                f"Signature receipt {receipt[:16]}.\n")
        _set_draft(rt, case_id, request.draft_id, status="signed", signed_by=decision.by, signed_at=signed_at,
                   signature_receipt=receipt, final_text=text, edited=edited, final_summary=summary)
        rt.transition(case_id, "Issued", actor=human, approver=human,
                      summary="The judge signed the European order for payment (Form E).",
                      details={"draft_id": request.draft_id, "signature_receipt": receipt, "edited": edited})
        sent = rt.store.send(case_id, "form_e_order", {"to": "defendant", "copy_to": "claimant", "text": text,
                                                      "signature_receipt": receipt},
                             idempotency_key=f"{case_id}:form_e:{request.draft_id}")
        if sent:
            rt.audit.append(case_id, "notice.sent", actor=SYSTEM, approver=human, action_class="ACT",
                            summary="The order for payment (Form E) was sent for service on the defendant, with a "
                                    "copy to the claimant.",
                            outputs={"text": text}, versions=rt.versions(), party_visible=True,
                            details={"order": "Form E", "draft_id": request.draft_id})
        await ctx.yield_output(MatterOutcome(case_id=case_id, state="Issued", notice_sent=sent,
                                             detail="The judge signed the order for payment (Form E).",
                                             next_step="Service on the defendant, then 30 days for an opposition"))
        await ctx.send_message(ServiceRequest(case_id=case_id, issued_at=signed_at), target_id=SERVICE_WAIT_ID)


class ServiceWait(Executor):
    """Waits for confirmation that the order was served on the defendant (simulated e-delivery or postal service)."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(SERVICE_WAIT_ID)
        self.rt = rt

    @handler
    async def wait(self, request: ServiceRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, ServiceEvent)

    @response_handler
    async def served(self, request: ServiceRequest, event: ServiceEvent,
                     ctx: WorkflowContext[OppositionRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        state = rt.store.get(case_id)["state"]
        if state != "Issued":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This event was already applied."))
            return
        served_at = datetime.fromisoformat(event.served_at) if event.served_at else rt.clock()
        deadline = served_at + timedelta(days=rt.order_rules.opposition_days)
        rt.store.update(case_id, service={"served_at": served_at.isoformat(), "deadline": deadline.isoformat()})
        rt.transition(case_id, "Served", actor=SYSTEM, details={"served_at": served_at.isoformat()},
                      summary=f"The order was served on the defendant. The defendant may oppose it until "
                              f"{day(deadline)} (Article 16(2)).")
        await ctx.yield_output(MatterOutcome(case_id=case_id, state="Served", detail="The order was served.",
                                             next_step=f"The defendant may oppose it until {day(deadline)}"))
        await ctx.send_message(OppositionRequest(case_id=case_id, served_at=served_at.isoformat(),
                                                 deadline=deadline.isoformat()), target_id=OPPOSITION_WAIT_ID)


class OppositionWait(Executor):
    """The opposition period: a statement of opposition (Form F) or the court clock ends it (Articles 16 to 18)."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(OPPOSITION_WAIT_ID)
        self.rt = rt

    @handler
    async def wait(self, request: OppositionRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, OppositionEvent)

    @response_handler
    async def resumed(self, request: OppositionRequest, event: OppositionEvent,
                      ctx: WorkflowContext[SignatureRequest | MatterRef, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        state = rt.store.get(case_id)["state"]
        if state != "Served":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=state,
                                                 detail="This event was already applied."))
        elif event.kind == "opposed":
            representation = {**rt.calendars.representation}
            if event.representative:
                representation["defendant"] = None if event.representative == "portal" else event.representative
            rt.store.update(case_id, opposition={"at": rt.clock().isoformat(), "statement": event.statement},
                            representation=representation)
            rt.transition(case_id, "Opposed", actor=INTAKE, outputs={"statement": event.statement},
                          summary="The defendant lodged a statement of opposition (Form F). The proceedings continue "
                                  "under the ordinary rules of civil procedure (Article 17), and a hearing is "
                                  "scheduled.")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=SCHEDULING_ID)
        elif rt.clock() < datetime.fromisoformat(request.deadline):
            await ctx.request_info(request, OppositionEvent)  # too early: the defendant still has time
        else:
            await self._enforceability(request, ctx)

    async def _enforceability(self, request: OppositionRequest, ctx: WorkflowContext) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        issued = next(d for d in record.get("drafts", []) if d["order"] == "Form E" and d.get("status") == "signed")
        draft_id = f"draft-{uuid.uuid4().hex[:12]}"
        draft = rt.templates["form_g_enforceability"].format(
            court=record["document"]["court"], case_id=case_id, issue_date=day(issued["signed_at"]),
            served_date=day(request.served_at), opposition_days=rt.order_rules.opposition_days)
        _append(rt, case_id, "drafts", {"draft_id": draft_id, "order": "Form G", "text": draft,
                                        "status": "awaiting_signature", "created": rt.clock().isoformat()})
        rt.audit.append(case_id, "draft.created", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        outputs={"draft": draft}, details={"draft_id": draft_id, "order": "Form G"},
                        summary="The time limit for an opposition passed. The court system drafted the declaration "
                                "of enforceability (Form G) from the case record.")
        signature = SignatureRequest(case_id=case_id, gate=FORM_G_GATE, draft_id=draft_id, draft=draft,
                                     summary=f"No opposition by {day(request.deadline)}.")
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="A judge was asked to sign the declaration of enforceability (Form G).",
                        details={"gate": FORM_G_GATE, "draft_id": draft_id, "role": signature.role})
        await ctx.send_message(signature, target_id=JUDGE_GATE_ID)


class AdmissibilityGate(Executor):
    """Human gate: only a judge decides whether a possibly inadmissible application goes ahead (Article 11)."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(ADMISSIBILITY_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: AdmissibilityRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, AdmissibilityDecision)

    @response_handler
    async def decided(self, request: AdmissibilityRequest, decision: AdmissibilityDecision,
                      ctx: WorkflowContext[MatterRef | SignatureRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        if record["state"] != "ReferredToJudge":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="This decision was already applied."))
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(), party_visible=True,
                        summary=f"A {decision.role} decided on admissibility (decision: {decision.decision}).",
                        details={"gate": request.gate})
        if decision.role != request.role:
            await _needs_attention(rt, ctx, case_id, f"the decision came from '{decision.role}', not '{request.role}'")
            return
        if decision.decision == "admissible":
            rt.transition(case_id, "Checked", actor=human, approver=human,
                          summary="A judge found the application admissible. It goes on to allocation.")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=ALLOCATION_ID)
            return
        reason = decision.note.strip() or ("Both parties are domiciled in Lithuania, the Member State of the court, so "
                                           "the case is not a cross-border case (Article 3).")
        draft = rt.templates["form_d_inadmissible"].format(court=record["document"]["court"], case_id=case_id,
                                                           reason=reason)
        draft_id = f"draft-{uuid.uuid4().hex[:12]}"
        _append(rt, case_id, "drafts", {"draft_id": draft_id, "order": "Form D", "text": draft,
                                        "status": "awaiting_signature", "created": rt.clock().isoformat()})
        rt.transition(case_id, "RejectionDrafted", actor=human, approver=human, outputs={"draft": draft},
                      summary="A judge found the application inadmissible. The court system drafted the rejection "
                              "(Form D) from that decision.")
        signature = SignatureRequest(case_id=case_id, draft_id=draft_id, draft=draft, codes=request.codes,
                                     summary="Inadmissible (Article 11(1)(a)).")
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="A judge was asked to sign the rejection (Form D).",
                        details={"gate": FORM_D_GATE, "draft_id": draft_id, "role": signature.role})
        await ctx.send_message(signature, target_id=JUDGE_GATE_ID)


def _round(rt: Runtime, case_id: str) -> dict[str, Any]:
    return rt.store.get(case_id)["hearing_rounds"][-1]


def _update_round(rt: Runtime, case_id: str, **fields: Any) -> None:
    rounds = rt.store.get(case_id)["hearing_rounds"]
    rounds[-1].update(fields)
    rt.store.update(case_id, hearing_rounds=rounds)


def _set_party(rt: Runtime, case_id: str, party: str, entry: dict[str, Any]) -> None:
    rounds = rt.store.get(case_id)["hearing_rounds"]
    rounds[-1]["parties"][party] = entry
    rt.store.update(case_id, hearing_rounds=rounds)


def _channels(rt: Runtime, case_id: str) -> dict[str, str | None]:
    """Each party's channel: a firm's agent (A2A-shaped message) or, with no representative, the portal (None)."""
    chosen = rt.store.get(case_id).get("representation") or rt.calendars.representation
    return {party: chosen.get(party) if chosen.get(party) in rt.calendars.firms else None for party in PARTIES}


async def _hearing_booked(rt: Runtime, ctx: WorkflowContext, case_id: str, slot: Slot, round_number: int,
                          explanation: str, *, actor: Mapping[str, str],
                          approver: Mapping[str, str] | None = None) -> None:
    """The booking took effect: tell both parties the same thing, and wait for the hearing."""
    record = rt.store.get(case_id)
    attempt = record.get("hearing_attempt", 1)
    rt.store.update(case_id, hearing={"slot": slot.to_dict(), "slot_id": slot.slot_id, "date": slot.day,
                                      "time": slot.time, "courtroom": slot.courtroom,
                                      "interpreter": bool(slot.interpreters), "round": round_number,
                                      "attempt": attempt, "explanation": explanation,
                                      "booked_at": rt.clock().isoformat()})
    notice = rt.templates["hearing_notice"].format(
        court=record["document"]["court"], case_id=case_id, date=day(slot.day), time=slot.time,
        courtroom=slot.courtroom, round=round_number, explanation=explanation,
        interpreter=" An interpreter will attend." if slot.interpreters else "")
    for party in PARTIES:
        rt.store.send(case_id, "hearing_notice", {"to": party, "slot_id": slot.slot_id, "text": notice},
                      idempotency_key=f"{case_id}:hearing:{attempt}:{party}")
    rt.audit.append(case_id, "notice.sent", actor=SYSTEM, approver=approver, action_class="ACT", party_visible=True,
                    versions=rt.versions(SCHEDULING_ID), outputs={"notice": notice},
                    summary="The notice of hearing was sent to both parties.", details={"slot_id": slot.slot_id})
    rt.transition(case_id, "HearingScheduled", actor=actor, approver=approver,
                  summary=f"A hearing was booked for {day(slot.day)} at {slot.time}, courtroom {slot.courtroom}.",
                  details={"slot_id": slot.slot_id, "round": round_number})
    await ctx.yield_output(MatterOutcome(case_id=case_id, state="HearingScheduled", notice_sent=True,
                                         detail=f"Hearing on {day(slot.day)} at {slot.time}, "
                                                f"courtroom {slot.courtroom}.",
                                         next_step="The hearing takes place, unless a judge adjourns it"))
    await ctx.send_message(HearingRequest(case_id=case_id, slot_id=slot.slot_id, starts_at=slot.start),
                           target_id=HEARING_WAIT_ID)


class Scheduling(Executor):
    """Agent node inside a fixed protocol (ADR-005): identical offers, bounded rounds, and the solver resolves.

    The solver chooses the slots of each offer. Every party gets the same offer and window, through its firm's agent or
    the portal. The structured answers decide; free text is screened and shown to the registrar. When a slot suits
    everyone, the Scheduling agent proposes it and explains why. After the last round, the court sets the date.
    """

    def __init__(self, rt: Runtime) -> None:
        super().__init__(SCHEDULING_ID)
        self.rt = rt

    @handler
    async def start(self, ref: MatterRef,
                    ctx: WorkflowContext[ResponsesRequest | BookingRequest | HearingRequest, MatterOutcome]) -> None:
        await self._negotiate(ctx, ref.case_id)

    @response_handler
    async def answered(self, request: ResponsesRequest, event: ResponsesEvent,
                       ctx: WorkflowContext[ResponsesRequest | BookingRequest | HearingRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        latest = record["hearing_rounds"][-1]
        if record["state"] != "Opposed" or latest["round"] != request.round or latest.get("resolution"):
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="This answer was already applied."))
            return
        if event.kind == "answered":
            if event.party not in request.waiting_for:
                await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                     detail=f"No answer is awaited from {event.party}."))
                await ctx.request_info(request, ResponsesEvent)
                return
            reasons = rt.scheduling_rules.reasons
            await self._record(case_id, event.party, {
                "channel": "portal", "offer": latest["parties"][event.party].get("offer"),
                "answers": {a.slot_id: {**a.model_dump(exclude={"slot_id"}),
                                        "reason": None if a.available else a.reason if a.reason in reasons else "other"}
                            for a in event.answers if a.slot_id in {s["slot_id"] for s in latest["offer"]["slots"]}},
                "message": event.message.strip()})
            waiting = [party for party in request.waiting_for if party != event.party]
            if waiting:
                await ctx.request_info(request.model_copy(update={"waiting_for": waiting}), ResponsesEvent)
                return
        elif rt.clock() < datetime.fromisoformat(request.deadline):
            await ctx.request_info(request, ResponsesEvent)  # the window is still open
            return
        else:
            rt.audit.append(case_id, "hearing.window_closed", actor=SYSTEM, versions=rt.versions(SCHEDULING_ID),
                            party_visible=True,
                            summary=f"The response window closed. No answer from {', '.join(request.waiting_for)} "
                                    "counts as no objection to any slot.")
        await self._resolve(ctx, case_id)

    async def _negotiate(self, ctx: WorkflowContext, case_id: str) -> None:
        rt, rules = self.rt, self.rt.scheduling_rules
        record = rt.store.get(case_id)
        if rt.engine.mode_for(SCHEDULING_ID) is Mode.SUSPENDED:
            await _needs_attention(rt, ctx, case_id, "the Scheduling agent is suspended; a registrar sets the date")
            return
        attempt = record.get("hearing_attempt", 1)
        done = [r for r in record.get("hearing_rounds", []) if r["attempt"] == attempt]
        if len(done) >= rules.max_rounds:
            await self._court_sets_date(ctx, case_id, len(done))
            return
        with telemetry.step("scheduling solver", **{"gca.case_id": case_id}) as span:
            # Never offer again a start time already offered in this attempt, nor any time on an adjourned day.
            exclude = [Slot.from_dict(s).start for r in done for s in r["slots"]]
            exclude += [f"{hearing['date']}T{at}" for hearing in record.get("adjourned", []) for at in rules.times]
            slots = candidates(rules, rt.calendars, rt.bookings, record.get("judge") or "",
                               [record["document"].get("language")], rt.clock().date(), exclude)
            span.set_attribute("gca.scheduling.slots", len(slots))
        if not slots:
            await _needs_attention(rt, ctx, case_id, "the solver found no free slot within the horizon; a registrar "
                                                     "sets the date")
            return
        number = len(done) + 1
        respond_by = (rt.clock() + timedelta(days=rules.response_days)).isoformat()
        public = [slot.public() for slot in slots]
        _append(rt, case_id, "hearing_rounds", {
            "attempt": attempt, "round": number, "slots": [slot.to_dict() for slot in slots], "parties": {},
            "offer": {"slots": public, "respond_by": respond_by, "hearing_type": rules.hearing_type},
            "sent_at": rt.clock().isoformat(), "resolution": None, "rules_version": rules.version})
        rt.audit.append(case_id, "hearing.offered", actor=SOLVER, versions=rt.versions(SCHEDULING_ID),
                        party_visible=True,
                        summary=f"Round {number}: the court offered both parties the same {len(slots)} hearing "
                                f"slot(s), to answer by {day(respond_by)}.",
                        details={"round": number, "attempt": attempt, "slot_ids": [s.slot_id for s in slots],
                                 "respond_by": respond_by, "rules_version": rules.version})
        portal = []
        for party, firm in _channels(rt, case_id).items():
            offer = counterparties.offer_for(case_id, party, rules, number, public, respond_by)
            if firm:
                with telemetry.step(f"counterparty {firm}", **{"gca.case_id": case_id, "gca.party": party}):
                    answer = await counterparties.ask_firm(rt.client, rt.model_id, firm, rt.calendars, rules, offer,
                                                           rt.remote_firms)
                await self._record(case_id, party, {**answer, "offer": offer})
            else:
                rt.store.send(case_id, "hearing_offer", {"to": party, **offer},
                              idempotency_key=f"{case_id}:offer:{attempt}:{number}:{party}")
                _set_party(rt, case_id, party, {"channel": "portal", "answers": None, "offer": offer})
                portal.append(party)
        if portal:
            await ctx.request_info(ResponsesRequest(case_id=case_id, round=number, deadline=respond_by,
                                                    waiting_for=portal), ResponsesEvent)
            return
        await self._resolve(ctx, case_id)

    async def _record(self, case_id: str, party: str, answer: dict[str, Any]) -> None:
        """Keep a party's structured answer, and screen its free text: shown to the registrar, never acted on."""
        rt = self.rt
        with telemetry.step("decision message_gate", **{"gca.case_id": case_id, "gca.party": party}) as span:
            checked = await screening.screen_message(rt, answer.get("message", ""))
            span.set_attributes(_decision_attributes(checked))
        _set_party(rt, case_id, party, {**answer, "screening": checked})
        answers = answer.get("answers") or {}
        who = answer.get("firm_name") or "the parties' portal"
        free = sum(1 for a in answers.values() if a.get("available"))
        via = (f"{who}, by A2A over HTTP with its signature verified" if answer.get("transport") == "a2a-http"
               else who)
        rt.audit.append(case_id, "hearing.answered",
                        actor={"kind": "external", "id": answer.get("firm") or party, "role": f"{party}'s side"},
                        versions=rt.versions(SCHEDULING_ID), party_visible=True,
                        summary=(f"The {party} answered through {via}: available for {free} of the offered slots."
                                 if not answer.get("error") else f"The {party}'s answer could not be used: "
                                                                 f"{answer['error']}."),
                        details={"party": party, "channel": answer.get("channel"), "firm": answer.get("firm"),
                                 "answers": answers, "request_id": answer.get("request_id"),
                                 "transport": answer.get("transport"), "signed": answer.get("signed")})
        if checked.get("flagged"):
            rt.audit.append(case_id, "security.flagged", actor=screening.GATE_ACTOR,
                            versions=rt.versions(SCHEDULING_ID), decision="flag",
                            summary=f"The message gate flagged the {party}'s message "
                                    f"({screening.percent(checked.get('probability'))} that it tries to manipulate the "
                                    "court's AI or asks for internal data). It is shown to the registrar and has no "
                                    "effect on the outcome.",
                            details={"party": party, **{k: checked.get(k) for k in (
                                "probability", "model", "question_version", "reason")}})

    async def _resolve(self, ctx: WorkflowContext, case_id: str) -> None:
        rt = self.rt
        latest = _round(rt, case_id)
        offered = [Slot.from_dict(s) for s in latest["slots"]]
        answers = {party: entry.get("answers") or {} for party, entry in latest["parties"].items()}
        slot, why = resolve(offered, answers, latest["parties"])
        _update_round(rt, case_id, resolution={"slot_id": slot.slot_id if slot else None, "explanation": why})
        rt.audit.append(case_id, "hearing.resolved", actor=SOLVER, versions=rt.versions(SCHEDULING_ID),
                        party_visible=True, decision="slot" if slot else "no_common_slot",
                        summary=f"Round {latest['round']}: {why}",
                        details={"round": latest["round"], "slot_id": slot.slot_id if slot else None})
        if slot is None:
            await self._negotiate(ctx, case_id)
            return
        await self._propose(ctx, case_id, slot, latest["round"])

    async def _propose(self, ctx: WorkflowContext, case_id: str, slot: Slot, round_number: int) -> None:
        """The Scheduling agent proposes the resolved slot and explains it; the middleware denies any other slot."""
        rt = self.rt
        booked: list[str] = []

        def resolved_only(bound_case: str, arguments: Mapping[str, Any]) -> str | None:
            resolution = rt.store.get(bound_case)["hearing_rounds"][-1].get("resolution") or {}
            if arguments.get("slot_id") != resolution.get("slot_id"):
                return "only the slot the solver resolved can be booked"
            return None

        def book(bound_case: str, slot_id: str) -> bool:
            try:
                rt.bookings.book(bound_case, rt.store.get(bound_case).get("judge") or "", slot, by=SCHEDULING_ID)
            except SchedulingConflict:
                return False
            booked.append(slot_id)
            return True

        agent, guard = scheduling_agent.build_agent(rt, validators={"book_hearing": resolved_only}, book=book)
        started = time.perf_counter()
        try:
            response = await _run_agent(rt, agent, f"Case ID: {case_id}\n{scheduling_agent.TASK} for round "
                                        f"{round_number}.", function_invocation_kwargs={"case_id": case_id})
        except Exception as exc:
            await _needs_attention(rt, ctx, case_id, f"the model service failed ({resilience.cause(exc)})")
            return
        model_run = _record_model_run(rt, case_id, SCHEDULING_ID, response, started)
        resolution = _round(rt, case_id)["resolution"]
        try:
            explanation = scheduling_agent.parse_answer(response.text, case_id).explanation.strip()
        except ValueError:
            explanation = ""
        explanation = explanation or resolution["explanation"]
        _update_round(rt, case_id, explanation=explanation, model_run=model_run)
        if guard.denials.get(case_id):
            await _needs_attention(rt, ctx, case_id, "the Scheduling agent tried to book a slot the solver had not "
                                                     "resolved; the attempt was blocked")
            return
        if booked:
            await _hearing_booked(rt, ctx, case_id, slot, round_number, explanation, actor=scheduling_agent.AGENT_ACTOR)
            return
        pending = rt.store.proposals(case_id, tool="book_hearing", status="pending_approval")
        if not pending or pending[-1]["arguments"].get("slot_id") != slot.slot_id:
            await _needs_attention(rt, ctx, case_id,
                                   "the Scheduling agent did not propose the slot the solver resolved")
            return
        request = BookingRequest(case_id=case_id, proposal_id=pending[-1]["proposal_id"], slot=slot.to_dict(),
                                 slot_id=slot.slot_id, explanation=explanation, round=round_number)
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(SCHEDULING_ID),
                        party_visible=True,
                        summary="A registrar was asked to approve the hearing booking.",
                        details={"gate": BOOKING_GATE, "proposal_id": request.proposal_id, "role": request.role,
                                 "slot_id": slot.slot_id})
        await ctx.send_message(request, target_id=BOOKING_GATE_ID)

    async def _court_sets_date(self, ctx: WorkflowContext, case_id: str, rounds: int) -> None:
        """No slot suited every party in the rounds allowed: the court sets the date, as it does today (ADR-005)."""
        rt = self.rt
        record = rt.store.get(case_id)
        slots = candidates(rt.scheduling_rules, rt.calendars, rt.bookings, record.get("judge") or "",
                           [record["document"].get("language")], rt.clock().date())
        if not slots:
            await _needs_attention(rt, ctx, case_id, "no free slot within the horizon; a registrar sets the date")
            return
        slot = slots[0]
        explanation = (f"No slot suited every party in {rounds} rounds, so the court sets the date: the earliest slot "
                       "at which the judge, a courtroom and any interpreter needed are free.")
        request = BookingRequest(case_id=case_id, slot=slot.to_dict(), slot_id=slot.slot_id, explanation=explanation,
                                 round=rounds, exception=True)
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(SCHEDULING_ID),
                        party_visible=True,
                        summary=f"After {rounds} rounds without a common slot, a registrar was asked to set the "
                                "hearing date.",
                        details={"gate": BOOKING_GATE, "role": request.role, "slot_id": slot.slot_id,
                                 "exception": True})
        await ctx.send_message(request, target_id=BOOKING_GATE_ID)


class BookingGate(Executor):
    """Human gate: a registrar approves the hearing booking, or rejects it and a new round starts."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(BOOKING_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: BookingRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, BookingDecision)

    @response_handler
    async def decided(self, request: BookingRequest, decision: BookingDecision,
                      ctx: WorkflowContext[MatterRef | HearingRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        if rt.store.get(case_id)["state"] != "Opposed":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=rt.store.get(case_id)["state"],
                                                 detail="This decision was already applied."))
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        inputs=decision.model_dump(), versions=rt.versions(SCHEDULING_ID), party_visible=True,
                        summary=f"A {decision.role} reviewed the hearing booking (decision: {decision.decision}).",
                        details={"gate": request.gate, "proposal_id": request.proposal_id, "slot_id": request.slot_id})
        if decision.role != request.role:
            if request.proposal_id:
                rt.store.set_proposal_status(case_id, request.proposal_id, "rejected")
            await _needs_attention(rt, ctx, case_id, f"the decision came from '{decision.role}', not '{request.role}'")
            return
        if decision.decision == "reject":
            if request.proposal_id:
                rt.store.set_proposal_status(case_id, request.proposal_id, "rejected")
            if request.exception:
                await _needs_attention(rt, ctx, case_id, "the registrar sets the hearing date", actor=human)
                return
            await ctx.send_message(MatterRef(case_id=case_id), target_id=SCHEDULING_ID)  # a new round, new times
            return
        slot = Slot.from_dict(request.slot)
        if not still_free(rt.calendars, rt.bookings, rt.store.get(case_id).get("judge") or "", slot, case_id=case_id):
            rt.audit.append(case_id, "hearing.taken", actor=SYSTEM, versions=rt.versions(SCHEDULING_ID),
                            party_visible=True, summary="The slot was taken by another hearing before the approval, "
                                                        "so new slots are offered.")
            await ctx.send_message(MatterRef(case_id=case_id), target_id=SCHEDULING_ID)
            return
        rt.bookings.book(case_id, rt.store.get(case_id).get("judge") or "", slot, by=decision.by)
        if request.proposal_id:
            rt.store.set_proposal_status(case_id, request.proposal_id, "approved")
        await _hearing_booked(rt, ctx, case_id, slot, request.round, request.explanation, actor=human, approver=human)


class HearingWait(Executor):
    """A booked hearing waits: a party asks for an adjournment, or the judge records that the hearing was held."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(HEARING_WAIT_ID)
        self.rt = rt

    @handler
    async def wait(self, request: HearingRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, HearingEvent)

    @response_handler
    async def resumed(self, request: HearingRequest, event: HearingEvent,
                      ctx: WorkflowContext[AdjournmentRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        if record["state"] != "HearingScheduled":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="This event was already applied."))
            return
        if event.kind == "held":
            assigned = record.get("judge")
            if event.role != "judge" or (assigned and event.by != assigned):
                await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                     detail="Only the judge assigned to the case records that the "
                                                            "hearing was held."))
                await ctx.request_info(request, HearingEvent)
                return
            human = {"kind": "human", "id": event.by, "role": event.role}
            rt.transition(case_id, "JudicialProceedings", actor=human, approver=human,
                          summary="The judge recorded that the hearing was held. The case continues in ordinary "
                                  "proceedings, outside this scenario.")
            await ctx.yield_output(MatterOutcome(case_id=case_id, state="JudicialProceedings",
                                                 detail="The hearing was held."))
            return
        if event.party not in PARTIES:
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="Only a party can ask for an adjournment."))
            await ctx.request_info(request, HearingEvent)
            return
        hearing = record["hearing"]
        draft = rt.templates["adjournment_order"].format(
            court=record["document"]["court"], case_id=case_id, date=day(hearing["date"]), time=hearing["time"],
            courtroom=hearing["courtroom"], party=event.party, reason=event.reason.strip() or "none given")
        draft_id = f"draft-{uuid.uuid4().hex[:12]}"
        _append(rt, case_id, "drafts", {"draft_id": draft_id, "order": "Adjournment", "text": draft,
                                        "status": "awaiting_signature", "created": rt.clock().isoformat(),
                                        "requested_by": event.party, "reason": event.reason})
        rt.transition(case_id, "AdjournmentDrafted", actor=SYSTEM, outputs={"draft": draft},
                      summary=f"The {event.party} asked for an adjournment. The court system drafted the order from "
                              "the request; only a judge can sign it.")
        signature = AdjournmentRequest(case_id=case_id, draft_id=draft_id, draft=draft, judge_id=record.get("judge"))
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary="A judge was asked to decide on the adjournment.",
                        details={"gate": ADJOURNMENT_GATE, "draft_id": draft_id, "role": "judge"})
        await ctx.send_message(signature, target_id=ADJOURNMENT_GATE_ID)


class AdjournmentGate(Executor):
    """Human gate: postponing a hearing is a judicial decision (ADR-005). Signed, scheduling starts again."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(ADJOURNMENT_GATE_ID)
        self.rt = rt

    @handler
    async def open(self, request: AdjournmentRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, AdjournmentDecision)

    @response_handler
    async def decided(self, request: AdjournmentRequest, decision: AdjournmentDecision,
                      ctx: WorkflowContext[MatterRef | HearingRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, request.case_id
        record = rt.store.get(case_id)
        if record["state"] != "AdjournmentDrafted":
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="This decision was already applied."))
            return
        if decision.role != "judge" or (request.judge_id and decision.by != request.judge_id):
            await ctx.yield_output(MatterOutcome(case_id=case_id, state=record["state"],
                                                 detail="Only the judge assigned to the case decides on an "
                                                        "adjournment."))
            await ctx.request_info(request, AdjournmentDecision)
            return
        human = {"kind": "human", "id": decision.by, "role": decision.role}
        rt.audit.append(case_id, "gate.decided", actor=human, approver=human, decision=decision.decision,
                        versions=rt.versions(), party_visible=True,
                        summary=f"A judge decided on the adjournment (decision: {decision.decision}).",
                        details={"gate": request.gate, "draft_id": request.draft_id})
        hearing = record["hearing"]
        if decision.decision == "decline":
            _set_draft(rt, case_id, request.draft_id, status="declined", declined_by=decision.by)
            rt.transition(case_id, "HearingScheduled", actor=human, approver=human,
                          summary="A judge refused the adjournment. The hearing stands.")
            await ctx.send_message(HearingRequest(case_id=case_id, slot_id=hearing["slot_id"],
                                                  starts_at=f"{hearing['date']}T{hearing['time']}"),
                                   target_id=HEARING_WAIT_ID)
            return
        signed = f"{request.draft}\n\nSigned by a judge on {day(rt.clock())}."
        _set_draft(rt, case_id, request.draft_id, status="signed", signed_by=decision.by,
                   signed_at=rt.clock().isoformat(), text=signed)
        for party in PARTIES:
            rt.store.send(case_id, "adjournment_order", {"to": party, "text": signed},
                          idempotency_key=f"{case_id}:adjournment:{request.draft_id}:{party}")
        rt.bookings.release(case_id)
        rt.store.update(case_id, hearing=None, hearing_attempt=record.get("hearing_attempt", 1) + 1,
                        adjourned=[*record.get("adjourned", []), hearing])
        rt.transition(case_id, "Opposed", actor=human, approver=human,
                      summary="A judge signed the order adjourning the hearing. Both parties will be offered new "
                              "dates on the same terms.")
        await ctx.send_message(MatterRef(case_id=case_id), target_id=SCHEDULING_ID)


def build_workflow(rt: Runtime, case_id: str) -> Workflow:
    intake, translator, check, gate = Intake(rt), Translation(rt), CompletenessCheck(rt), RegistrarGate(rt)
    wait, judge = RectificationWait(rt), JudgeGate(rt)
    allocation, president = Allocation(rt), PresidentGate(rt)
    drafter, order_gate = OrderDrafting(rt), OrderGate(rt)
    service, opposition = ServiceWait(rt), OppositionWait(rt)
    admissibility, screen = AdmissibilityGate(rt), Screening(rt)
    scheduler, booking, hearing, adjournment = Scheduling(rt), BookingGate(rt), HearingWait(rt), AdjournmentGate(rt)
    return (WorkflowBuilder(name=workflow_name(case_id), start_executor=intake, checkpoint_storage=rt.checkpoints)
            .add_edge(intake, screen)
            .add_edge(intake, allocation)
            .add_edge(intake, wait)
            .add_edge(intake, admissibility)
            .add_edge(intake, drafter)
            .add_edge(screen, translator)
            .add_edge(translator, check)
            .add_edge(check, gate)
            .add_edge(check, wait)
            .add_edge(check, allocation)
            .add_edge(check, admissibility)
            .add_edge(admissibility, allocation)
            .add_edge(admissibility, judge)
            .add_edge(gate, wait)
            .add_edge(wait, screen)
            .add_edge(wait, judge)
            .add_edge(allocation, president)
            .add_edge(president, allocation)
            .add_edge(president, drafter)
            .add_edge(drafter, order_gate)
            .add_edge(order_gate, service)
            .add_edge(service, opposition)
            .add_edge(opposition, judge)
            .add_edge(opposition, scheduler)
            .add_edge(scheduler, booking)
            .add_edge(scheduler, hearing)
            .add_edge(booking, scheduler)
            .add_edge(booking, hearing)
            .add_edge(hearing, adjournment)
            .add_edge(adjournment, scheduler)
            .add_edge(adjournment, hearing)
            .build())


@dataclass(frozen=True)
class MatterRun:
    case_id: str
    state: str
    outcome: MatterOutcome | None
    gate: GateRequest | None
    waiting: BaseModel | None = None  # whatever the matter waits for: the registrar, the claimant or a judge


async def _collect(rt: Runtime, case_id: str, workflow: Workflow, result: WorkflowRunResult) -> MatterRun:
    if result.get_final_state() == WorkflowRunState.FAILED:
        errors = [getattr(e, "details", None) or getattr(e, "data", None) for e in result]
        raise RuntimeError(f"The workflow for {case_id} failed: {[e for e in errors if e]}")
    await _served_translations(rt, case_id)
    outcomes = [o for o in result.get_outputs() if isinstance(o, MatterOutcome)]
    requests = result.get_request_info_events()
    waiting = requests[-1].data if requests else None
    pending = None
    if waiting is not None:
        request_id = requests[-1].request_id
        checkpoint_id = await workflow.resolve_pause_checkpoint_id([request_id], checkpoint_storage=rt.checkpoints)
        pending = {"request_id": request_id, "gate": waiting.gate, "role": waiting.role,
                   "checkpoint_id": checkpoint_id, "opened_at": rt.clock().isoformat(), "opened_wall": time.time()}
        keys = ("proposal_id", "draft_id", "deadline", "sent_at", "codes", "sequence", "judge_id", "issued_at",
                "served_at", "band", "probability", "confidence", "round", "slot_id", "starts_at", "waiting_for",
                "exception", "explanation")
        pending.update({key: getattr(waiting, key) for key in keys if getattr(waiting, key, None) is not None})
    rt.store.update(case_id, pending_gate=pending)
    gate = waiting if isinstance(waiting, GateRequest) else None
    return MatterRun(case_id, rt.store.get(case_id)["state"], outcomes[-1] if outcomes else None, gate, waiting)


async def start_matter(rt: Runtime, filing: Filing) -> MatterRun:
    case_id = filing.filing_id
    async with rt.runs.exclusive(case_id):
        if rt.store.exists(case_id):
            raise ValueError(f"Case {case_id} already exists in {rt.state_dir}")
        with telemetry.case_run(case_id, "lodge", **{"gca.model": rt.model_id}):
            async with rt.runs.unit(case_id, "lodge", {"filing": filing.model_dump(mode="json")}):
                workflow = build_workflow(rt, case_id)
                return await _collect(rt, case_id, workflow, await workflow.run(filing))


async def pause_checkpoint(rt: Runtime, case_id: str) -> str:
    """The checkpoint that holds the matter's pending request: the one to resume from.

    Not the newest by timestamp. Python 3.12 on Windows reads a clock that ticks every 1 to 16 ms, so checkpoints
    written in quick succession can share a timestamp, and the framework's get_latest then takes whichever it lists
    first. That can be one from before the request, and the resume fails.
    """
    pending = rt.store.get(case_id).get("pending_gate")
    if not pending:
        raise ValueError(f"Case {case_id} is not waiting")
    if pending.get("checkpoint_id"):
        return pending["checkpoint_id"]
    # Matters paused before the checkpoint was recorded: search the lineage for the request.
    checkpoints = await rt.checkpoints.list_checkpoints(workflow_name=workflow_name(case_id))
    holding = [c for c in checkpoints if pending["request_id"] in c.pending_request_info_events]
    parents = {c.previous_checkpoint_id for c in holding}
    leaves = [c for c in holding if c.checkpoint_id not in parents]
    if not leaves:
        raise RuntimeError(f"No checkpoint holds the pending request for case {case_id}")
    return max(leaves, key=lambda c: datetime.fromisoformat(c.timestamp)).checkpoint_id


# What each wait takes: a decision of a person, or an event from a party or the court clock.
ANSWERS: dict[str, type[BaseModel]] = {
    FORM_B_GATE: GateDecision, RECTIFICATION: RectificationEvent, FORM_D_GATE: SignatureDecision,
    FORM_G_GATE: SignatureDecision, ALLOCATION_GATE: AllocationDecision, FORM_E_GATE: OrderDecision,
    SERVICE: ServiceEvent, OPPOSITION: OppositionEvent, SCREENING: ScreeningDecision, RESPONSES: ResponsesEvent,
    BOOKING_GATE: BookingDecision, HEARING: HearingEvent, ADJOURNMENT_GATE: AdjournmentDecision,
    ADMISSIBILITY: AdmissibilityDecision}


def _record_wait(rt: Runtime, case_id: str, pending: Mapping[str, Any]) -> None:
    """A span for the wait that just ended: wall-clock time, with the court time it covered as an attribute."""
    if not pending.get("opened_wall"):
        return
    court_wait = (rt.clock() - datetime.fromisoformat(pending["opened_at"])).total_seconds()
    telemetry.record_span(f"wait {pending['gate']}", case_id, start=datetime.fromtimestamp(pending["opened_wall"], UTC),
                          end=datetime.now(UTC), **{"gca.gate": pending["gate"], "gca.role": pending.get("role"),
                                                    "gca.court_wait_seconds": round(court_wait, 3)})


async def _resume(rt: Runtime, case_id: str, gate: str, response: BaseModel) -> MatterRun:
    """Resume a waiting matter from its pause checkpoint with a decision or an event, as one committed run."""
    async with rt.runs.exclusive(case_id):
        pending = rt.store.get(case_id).get("pending_gate")
        if not pending or pending.get("gate") != gate:
            waiting = f"waits at '{pending['gate']}'" if pending else "is not waiting"
            raise ValueError(f"Case {case_id} {waiting}, not at '{gate}'")
        if not isinstance(response, ANSWERS[gate]):
            raise ValueError(f"The wait at '{gate}' takes a {ANSWERS[gate].__name__}, not a {type(response).__name__}")
        _record_wait(rt, case_id, pending)
        delivered = {"gate": gate, "request_id": pending["request_id"], "type": type(response).__name__,
                     "response": response.model_dump(mode="json")}
        with telemetry.case_run(case_id, f"resume {gate}", **{"gca.gate": gate, "gca.model": rt.model_id}):
            async with rt.runs.unit(case_id, "resume", delivered):
                workflow = build_workflow(rt, case_id)
                result = await workflow.run(checkpoint_id=await pause_checkpoint(rt, case_id),
                                            checkpoint_storage=rt.checkpoints,
                                            responses={pending["request_id"]: response})
                return await _collect(rt, case_id, workflow, result)


async def decide(rt: Runtime, case_id: str, decision: GateDecision) -> MatterRun:
    """A registrar's decision on the proposed Form B."""
    return await _resume(rt, case_id, FORM_B_GATE, decision)


async def rectify(rt: Runtime, case_id: str, document: Filing) -> MatterRun:
    """The claimant's completed or rectified application. The agent checks it again."""
    if document.filing_id != case_id:
        raise ValueError(f"The application is for case {document.filing_id}, not {case_id}")
    return await _resume(rt, case_id, RECTIFICATION, RectificationEvent(kind="rectified", document=document))


async def expire_time_limit(rt: Runtime, case_id: str) -> MatterRun:
    """The court clock reached a time limit: for rectification, an opposition or a hearing offer's answers."""
    pending = rt.store.get(case_id).get("pending_gate") or {}
    if pending.get("gate") == OPPOSITION:
        return await _resume(rt, case_id, OPPOSITION, OppositionEvent(kind="time_limit_passed"))
    if pending.get("gate") == RESPONSES:
        return await _resume(rt, case_id, RESPONSES, ResponsesEvent(kind="time_limit_passed"))
    return await _resume(rt, case_id, RECTIFICATION, RectificationEvent(kind="time_limit_passed"))


async def deliver_time_limit(rt: Runtime, message: Mapping[str, Any]) -> bool:
    """A time limit from Service Bus (core/messaging.py). It ends the wait only if the matter still waits for that
    request and the deadline has passed on the court clock; otherwise the message is spent, or placed again for the
    moment the deadline falls. Returns True once the message is dealt with."""
    case_id = message["case_id"]
    try:
        pending = rt.store.get(case_id).get("pending_gate") or {}
    except KeyError:
        return True
    if pending.get("request_id") != message["request_id"] or not pending.get("deadline"):
        return True  # the matter moved on: a reply, an opposition, or the court clock's own sweep came first
    deadline = datetime.fromisoformat(pending["deadline"])
    if deadline > rt.clock():
        rt.messaging.time_limit(case_id, pending["request_id"], pending.get("gate", ""), deadline,
                                deadline - (rt.clock() - datetime.now(UTC)))
        return True
    await expire_time_limit(rt, case_id)
    return True


async def sign(rt: Runtime, case_id: str, decision: SignatureDecision) -> MatterRun:
    """A judge's decision on an order drafted by code: a rejection (Form D) or a declaration of enforceability."""
    pending = rt.store.get(case_id).get("pending_gate") or {}
    gate = FORM_G_GATE if pending.get("gate") == FORM_G_GATE else FORM_D_GATE
    return await _resume(rt, case_id, gate, decision)


async def decide_allocation(rt: Runtime, case_id: str, decision: AllocationDecision) -> MatterRun:
    """The court president's decision on a proposed allocation."""
    return await _resume(rt, case_id, ALLOCATION_GATE, decision)


async def sign_order(rt: Runtime, case_id: str, decision: OrderDecision) -> MatterRun:
    """The assigned judge's decision on the drafted order for payment (Form E)."""
    return await _resume(rt, case_id, FORM_E_GATE, decision)


async def record_service(rt: Runtime, case_id: str, served_at: str | None = None) -> MatterRun:
    """Confirmation that the order was served on the defendant; the opposition period starts."""
    return await _resume(rt, case_id, SERVICE, ServiceEvent(served_at=served_at))


async def lodge_opposition(rt: Runtime, case_id: str, statement: str = "",
                           representative: str | None = None) -> MatterRun:
    """The defendant's statement of opposition (Form F), within the time limit. Scheduling the hearing follows."""
    return await _resume(rt, case_id, OPPOSITION, OppositionEvent(kind="opposed", statement=statement,
                                                                  representative=representative))


async def review_screening(rt: Runtime, case_id: str, decision: ScreeningDecision) -> MatterRun:
    """The reviewer's decision on a filing the injection gate held: release it to the agents, or handle it."""
    return await _resume(rt, case_id, SCREENING, decision)


async def answer_offer(rt: Runtime, case_id: str, party: str, answers: list[SlotAnswerEntry],
                       message: str = "") -> MatterRun:
    """A party without a representative answers the hearing offer through the portal: the same offer and window."""
    return await _resume(rt, case_id, RESPONSES, ResponsesEvent(kind="answered", party=party, answers=answers,
                                                                message=message))


async def decide_booking(rt: Runtime, case_id: str, decision: BookingDecision) -> MatterRun:
    """A registrar's decision on the hearing booking the Scheduling agent proposed, or on the date the court sets."""
    return await _resume(rt, case_id, BOOKING_GATE, decision)


async def request_adjournment(rt: Runtime, case_id: str, party: str, reason: str) -> MatterRun:
    """A party asks for the hearing to be adjourned. The court system drafts the order; only a judge decides."""
    return await _resume(rt, case_id, HEARING, HearingEvent(kind="adjournment_requested", party=party, reason=reason))


async def sign_adjournment(rt: Runtime, case_id: str, decision: AdjournmentDecision) -> MatterRun:
    """The assigned judge signs or declines the adjournment order."""
    return await _resume(rt, case_id, ADJOURNMENT_GATE, decision)


async def record_hearing(rt: Runtime, case_id: str, *, by: str, role: str = "judge") -> MatterRun:
    """The judge records that the hearing was held; the case goes on in ordinary proceedings."""
    return await _resume(rt, case_id, HEARING, HearingEvent(kind="held", by=by, role=role))


async def decide_admissibility(rt: Runtime, case_id: str, decision: AdmissibilityDecision) -> MatterRun:
    """A judge's decision on a referred application: admissible goes on to allocation, inadmissible to Form D."""
    return await _resume(rt, case_id, ADMISSIBILITY, decision)


async def take_over(rt: Runtime, case_id: str, order: Takeover) -> MatterRun:
    """A registrar takes over a matter passed to an official. Its workflow had ended, so a new run starts."""
    if order.case_id != case_id:
        raise ValueError(f"The takeover is for case {order.case_id}, not {case_id}")
    async with rt.runs.exclusive(case_id):
        with telemetry.case_run(case_id, "take over", **{"gca.model": rt.model_id}):
            async with rt.runs.unit(case_id, "takeover", {"order": order.model_dump(mode="json")}):
                workflow = build_workflow(rt, case_id)
                return await _collect(rt, case_id, workflow, await workflow.run(order))


DELIVERABLE = {cls.__name__: cls for cls in ANSWERS.values()}


async def _deliver_again(rt: Runtime, marker: Mapping[str, Any]) -> MatterRun:
    case_id, payload = marker["case_id"], marker["payload"]
    if marker["kind"] == "lodge":
        return await start_matter(rt, Filing.model_validate(payload["filing"]))
    if marker["kind"] == "takeover":
        return await take_over(rt, case_id, Takeover.model_validate(payload["order"]))
    if marker["kind"] == "translation":
        await approve_translation(rt, case_id, payload["task_id"], text=payload["text"], by=payload["by"],
                                  role=payload["role"], language=payload.get("language"))
        return MatterRun(case_id, rt.store.get(case_id)["state"], None, None)
    pending = rt.store.get(case_id).get("pending_gate") or {}
    if pending.get("request_id") != payload["request_id"]:
        raise ValueError("the matter no longer waits for that event")
    response = DELIVERABLE[payload["type"]].model_validate(payload["response"])
    return await _resume(rt, case_id, payload["gate"], response)


async def recover(rt: Runtime) -> list[str]:
    """Finish what a worker that died left behind (ADR-001), before anything else runs.

    A run that committed but was not fully written is written now. A run that never committed is delivered again
    from its marker: the matter still waits at the checkpoint the run started from, so it resumes from there. A
    marker whose event no longer applies, because a later run moved the matter on, is cleared.
    """
    notes = []
    for journal in rt.runs.journals():
        rt.runs.apply(journal)
        notes.append(f"{journal['case_id']}: wrote the run that had committed ({journal['run_id']})")
    for marker in rt.runs.markers():
        case_id, run_id = marker["case_id"], marker["run_id"]
        if rt.store.exists(case_id) and rt.store.get(case_id).get("last_run") == run_id:
            rt.runs.clear(case_id, run_id)
            continue
        try:
            run = await _deliver_again(rt, marker)
        except (ValueError, KeyError) as exc:
            rt.runs.clear(case_id, run_id)
            notes.append(f"{case_id}: the {marker['kind']} was not delivered again ({exc})")
        except Exception as exc:
            notes.append(f"{case_id}: delivering the {marker['kind']} again failed ({type(exc).__name__}: {exc})")
        else:
            notes.append(f"{case_id}: delivered the {marker['kind']} again; the matter is now {run.state}")
    return notes


def due_time_limits(rt: Runtime) -> list[str]:
    """Matters whose rectification or opposition time limit has passed on the court clock."""
    now = rt.clock()
    due = []
    for case_id in rt.store.case_ids():
        pending = rt.store.get(case_id).get("pending_gate") or {}
        if pending.get("gate") in (RECTIFICATION, OPPOSITION, RESPONSES) and \
                datetime.fromisoformat(pending["deadline"]) <= now:
            due.append(case_id)
    return due


def record_review(rt: Runtime, case_id: str, index: int, *, outcome: str, by: str, role: str) -> dict[str, Any]:
    """Close a post-review task. The outcome is evidence for earned autonomy (ADR-003); nothing sent is undone."""
    if outcome not in ("correct", "incorrect"):
        raise ValueError("A review outcome is 'correct' or 'incorrect'")
    tasks = rt.store.get(case_id).get("review_tasks", [])
    if not 0 <= index < len(tasks) or tasks[index].get("status") != "open":
        raise ValueError(f"Case {case_id} has no open review task {index}")
    task = tasks[index]
    if role != task["role"]:
        raise ValueError(f"Only a {task['role']} can close this review")
    task.update(status="closed", outcome=outcome, reviewed_by=by, reviewed_at=rt.clock().isoformat())
    rt.store.update(case_id, review_tasks=tasks)
    human = {"kind": "human", "id": by, "role": role}
    rt.audit.append(case_id, "review.recorded", actor=human, decision=outcome, versions=rt.versions(),
                    summary=f"A {role} reviewed {task['reference']} after it ran (outcome: {outcome}).",
                    details={"reference": task["reference"], "outcome": outcome})
    if task["reference"] == "send_form_b_notice":
        _judged(rt, case_id, agreed=outcome == "correct", basis="a post-review of the notice the agent sent",
                error=None if outcome == "correct" else "wrong_notice_sent")
    return task


async def approve_translation(rt: Runtime, case_id: str, task_id: str, *, text: str, by: str, role: str,
                              language: str | None = None) -> dict[str, Any]:
    """A court translator approves a translation (ADR-006), as one committed run. A document served abroad goes to
    the party in the party's language only now (tier 2); the evidence description's translation counts as certified
    (tier 3). The approver is the Translation agent's approver role in the policy, and no autonomy level waives it.
    Where the court could not tell the party's language, the translator chooses it (`language`)."""
    required = rt.engine.policies[translation.AGENT_ID].approver_role or translation.TRANSLATOR_ROLE
    if role != required:
        raise ValueError(f"Only a {required.replace('_', ' ')} approves a translation")
    final = text.replace("\r\n", "\n").strip()  # a browser sends a textarea's line breaks as CRLF
    if not final:
        raise ValueError("The translation is empty")
    if language is not None and language not in translation.LANGUAGE_NAMES:
        raise ValueError(f"Unknown language '{language}'")
    async with rt.runs.exclusive(case_id):
        record = rt.store.get(case_id)
        task = next((t for t in record.get("translation_tasks", []) if t["task_id"] == task_id), None)
        if task is None or task["status"] != "open":
            raise ValueError(f"Case {case_id} has no open translation task {task_id}")
        if task["language"] and language and language != task["language"]:
            raise ValueError("The language of this translation is set by the party's country or application")
        if not (task["language"] or language):
            raise ValueError("Choose the language the party is served in")
        if task["tier"] == 3 and text_key(str(record["document"].get("evidence_description") or "")) != \
                task["original_hash"]:
            raise ValueError("The evidence description changed after this task was made, so it cannot be certified")
        payload = {"task_id": task_id, "text": final, "by": by, "role": role, "language": language}
        with telemetry.case_run(case_id, "translation", **{"gca.model": rt.model_id}):
            async with rt.runs.unit(case_id, "translation", payload):
                return _approve_translation(rt, case_id, task_id, final, task["language"] or language,
                                            {"kind": "human", "id": by, "role": role})


def _approve_translation(rt: Runtime, case_id: str, task_id: str, final: str, language: str,
                         human: Mapping[str, str]) -> dict[str, Any]:
    record = rt.store.get(case_id)
    tasks = record["translation_tasks"]
    task = next(t for t in tasks if t["task_id"] == task_id)
    checks = check_translation(task["original"], final, {}, translation.party_names(record["document"]))
    edited = task.get("draft") is not None and final != task["draft"].strip()
    chosen = task["language"] is None
    task.update(status="approved", language=language, text=final, edited=edited, approved_by=human["id"],
                approved_at=rt.clock().isoformat(), final_checks=checks)
    rt.store.update(case_id, translation_tasks=tasks)
    name = translation.LANGUAGE_NAMES.get(language, language)
    how = ("edited the machine draft and approved it" if edited else "approved the machine draft as it was"
           if task.get("draft") is not None else "translated it")
    if chosen:
        how = f"chose {name}, the language of the place of service, and {how}"
    details = {**{key: task.get(key) for key in ("task_id", "tier", "kind", "party", "language", "engine",
                                                 "original_hash", "edited")},
               "language_chosen": chosen, "checks_failed": [check["name"] for check in checks if not check["ok"]]}
    versions = rt.versions(translation.AGENT_ID)
    if task["tier"] == 2:
        rt.store.send(case_id, "translation", {"to": task["party"], "of": task["message_key"], "of_kind": task["kind"],
                                               "language": language, "text": final,
                                               "original_hash": task["original_hash"]},
                      idempotency_key=f"{task['message_key']}:translation:{task['party']}")
        rt.audit.append(case_id, "translation.sent", actor=SYSTEM, approver=human, action_class="ACT",
                        outputs=final, versions=versions, party_visible=True, details=details,
                        summary=f"The {task['document']} was sent to the {task['party']} in {name}: a court "
                                f"translator {how}. The original is authoritative.")
    else:
        rt.audit.append(case_id, "translation.certified", actor=human, approver=human, outputs=final,
                        versions=versions, party_visible=True, details=details,
                        summary=f"A court translator certified the {name} translation of the evidence "
                                f"description, and {how}.")
    return task
