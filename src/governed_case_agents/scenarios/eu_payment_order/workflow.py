"""Supervisor workflow for the first slice (ADR-001): intake, the completeness agent node, the registrar gate.

One workflow instance runs per matter and is named after the case. At the registrar gate the run stops with a
checkpoint and holds no compute; when the decision arrives, any process can resume it from that checkpoint.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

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

from ...core.policy import Mode, Outcome, PolicyRequest
from .agent import AGENT_ACTOR, AGENT_ID, build_agent, parse_result, send_form_b
from .models import (
    CompletenessResult,
    CompletenessStatus,
    Deficiency,
    Filing,
    GateDecision,
    GateRequest,
    Interest,
    MatterOutcome,
    MatterRef,
    Party,
)
from .rules import render_form_b, run_checklist
from .runtime import Runtime

for _type in (Filing, Party, Interest, MatterRef, GateRequest, GateDecision, MatterOutcome, CompletenessResult,
              CompletenessStatus, Deficiency, Decimal):
    register_checkpoint_type(_type)

SYSTEM = {"kind": "system", "id": "supervisor", "role": "case supervisor"}
FORM_B_GATE = "form_b_approval"


def workflow_name(case_id: str) -> str:
    return f"matter-{case_id}"


async def _needs_attention(rt: Runtime, ctx: WorkflowContext, case_id: str, reason: str,
                           actor: Mapping[str, str] = SYSTEM) -> None:
    """The exception route: anything the graph does not expect goes to a human, never to an improvising model."""
    rt.transition(case_id, rt.graph.exception_state, actor=actor, summary=f"Passed to a court official: {reason}.")
    await ctx.yield_output(MatterOutcome(case_id=case_id, state=rt.graph.exception_state, detail=reason,
                                         next_step="A registrar handles the matter"))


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
        rt.store.create(filing.filing_id, document, rt.graph.initial)
        rt.audit.append(filing.filing_id, "transition", actor=SYSTEM, summary="The court received the application.",
                        to_state=rt.graph.initial, trigger="filing_received", inputs=document,
                        versions=rt.versions(), party_visible=True)
        await ctx.send_message(MatterRef(case_id=filing.filing_id))


class CompletenessCheck(Executor):
    """Agent node: the agent works inside the node; the node decides where the matter goes next."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(AGENT_ID)
        self.rt = rt

    @handler
    async def check(self, ref: MatterRef, ctx: WorkflowContext[GateRequest, MatterOutcome]) -> None:
        rt, case_id = self.rt, ref.case_id
        mode = rt.engine.mode_for(AGENT_ID)
        if mode is Mode.SUSPENDED:
            await _needs_attention(rt, ctx, case_id, "the Filing Completeness agent is suspended")
            return

        agent, guard = build_agent(rt)
        try:
            response = await agent.run(
                f"Case ID: {case_id}\nCheck this application for a European Payment Order for completeness.",
                function_invocation_kwargs={"case_id": case_id},
            )
        except Exception as exc:
            await _needs_attention(rt, ctx, case_id, f"the model service failed ({type(exc).__name__})")
            return
        denials = guard.denials.get(case_id, 0)
        if denials >= rt.deny_threshold:
            await _needs_attention(rt, ctx, case_id, f"{denials} out-of-policy actions by the agent were blocked")
            return
        try:
            result = parse_result(response.text, case_id)
        except ValueError as exc:
            await _needs_attention(rt, ctx, case_id, f"the agent's answer could not be used ({exc})")
            return

        reported = {d.code for d in result.deficiencies}
        rule_codes = {d.code for d in run_checklist(Filing.model_validate(rt.store.get(case_id)["document"]))}
        problem = _inconsistency(result, reported, rule_codes, rt)
        if problem:
            await _needs_attention(rt, ctx, case_id, problem)
            return

        rt.store.update(case_id, completeness=result.model_dump(mode="json"))
        rt.transition(case_id, "Checked", actor=AGENT_ACTOR, outputs=result.model_dump(mode="json"),
                      summary="An AI agent checked the application for completeness.")
        if result.status is CompletenessStatus.COMPLETE:
            await ctx.yield_output(MatterOutcome(case_id=case_id, state="Checked",
                                                 detail="The application is complete.",
                                                 next_step="Allocation to a judge (next slice)"))
            return
        if result.status is CompletenessStatus.REFER_TO_JUDGE:
            rt.transition(case_id, "ReferredToJudge", actor=AGENT_ACTOR,
                          summary="The application was referred to a judge: it may not be a cross-border case.")
            await ctx.yield_output(MatterOutcome(case_id=case_id, state="ReferredToJudge", detail=result.summary,
                                                 next_step="A judge decides on admissibility"))
            return

        codes = sorted(reported)
        rt.transition(case_id, "Deficient", actor=AGENT_ACTOR,
                      summary=f"The application needs completion or rectification ({len(codes)} item(s)).")
        if mode is Mode.SHADOW:
            await _needs_attention(rt, ctx, case_id, "shadow mode: a registrar checks the application, and the agent's "
                                                     "proposal is kept for comparison")
            return
        if mode is Mode.POST_REVIEW:
            if not any(m["kind"] == "form_b_notice" for m in rt.store.outbox(case_id)):
                await _needs_attention(rt, ctx, case_id, "the agent found deficiencies but sent no Form B")
                return
            rt.transition(case_id, "AwaitingRectification", actor=AGENT_ACTOR,
                          summary="An AI agent sent a request to complete or rectify the application (Form B). "
                                  "A registrar will review it.")
            await ctx.yield_output(MatterOutcome(case_id=case_id, state="AwaitingRectification", notice_sent=True,
                                                 detail=f"Form B sent for {', '.join(codes)}; registrar review "
                                                        "pending.",
                                                 next_step="The claimant completes or rectifies the application"))
            return

        pending = rt.store.proposals(case_id, tool="send_form_b_notice", status="pending_approval")
        if not pending or sorted(pending[-1]["arguments"].get("deficiency_codes") or []) != codes:
            await _needs_attention(rt, ctx, case_id, "the agent's Form B proposal does not match its findings")
            return
        role = rt.engine.policies[AGENT_ID].approver_role or "registrar"
        court = rt.store.get(case_id)["document"]["court"]
        request = GateRequest(
            case_id=case_id, gate=FORM_B_GATE, role=role, proposal_id=pending[-1]["proposal_id"],
            deficiency_codes=codes, summary=result.summary, security_events=denials,
            notice_preview=render_form_b(rt.form_b_template, case_id=case_id, court=court, codes=codes, rules=rt.rules),
        )
        rt.audit.append(case_id, "gate.requested", actor=SYSTEM, versions=rt.versions(), party_visible=True,
                        summary=f"A {role} was asked to approve a request to complete or rectify the application.",
                        details={"gate": FORM_B_GATE, "proposal_id": request.proposal_id, "role": role,
                                 "security_events": denials})
        await ctx.send_message(request)


class RegistrarGate(Executor):
    """Human gate: waits, without compute, for a decision from the approver role."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__("registrar_gate")
        self.rt = rt

    @handler
    async def open(self, request: GateRequest, ctx: WorkflowContext) -> None:
        await ctx.request_info(request, GateDecision)

    @response_handler
    async def decided(self, request: GateRequest, decision: GateDecision,
                      ctx: WorkflowContext[None, MatterOutcome]) -> None:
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
        await ctx.yield_output(MatterOutcome(
            case_id=case_id, state="AwaitingRectification", notice_sent=sent,
            detail=f"Form B sent for {', '.join(codes)}.",
            next_step=f"The claimant has {rt.rules.rectification_days} days to complete or rectify the application"))


def build_workflow(rt: Runtime, case_id: str) -> Workflow:
    intake, check, gate = Intake(rt), CompletenessCheck(rt), RegistrarGate(rt)
    return (WorkflowBuilder(name=workflow_name(case_id), start_executor=intake, checkpoint_storage=rt.checkpoints)
            .add_edge(intake, check)
            .add_edge(check, gate)
            .build())


@dataclass(frozen=True)
class MatterRun:
    case_id: str
    state: str
    outcome: MatterOutcome | None
    gate: GateRequest | None


def _collect(rt: Runtime, case_id: str, result: WorkflowRunResult) -> MatterRun:
    if result.get_final_state() == WorkflowRunState.FAILED:
        errors = [getattr(e, "details", None) or getattr(e, "data", None) for e in result]
        raise RuntimeError(f"The workflow for {case_id} failed: {[e for e in errors if e]}")
    outcomes = [o for o in result.get_outputs() if isinstance(o, MatterOutcome)]
    requests = result.get_request_info_events()
    gate = requests[-1].data if requests else None
    pending = {"request_id": requests[-1].request_id, "gate": gate.gate, "role": gate.role,
               "proposal_id": gate.proposal_id} if requests else None
    rt.store.update(case_id, pending_gate=pending)
    return MatterRun(case_id, rt.store.get(case_id)["state"], outcomes[-1] if outcomes else None, gate)


async def start_matter(rt: Runtime, filing: Filing) -> MatterRun:
    if rt.store.exists(filing.filing_id):
        raise ValueError(f"Case {filing.filing_id} already exists in {rt.state_dir}")
    result = await build_workflow(rt, filing.filing_id).run(filing)
    return _collect(rt, filing.filing_id, result)


async def decide(rt: Runtime, case_id: str, decision: GateDecision) -> MatterRun:
    """Resume a matter waiting at a gate, from its latest checkpoint, with a human decision."""
    pending = rt.store.get(case_id).get("pending_gate")
    if not pending:
        raise ValueError(f"Case {case_id} is not waiting at a gate")
    checkpoint = await rt.checkpoints.get_latest(workflow_name=workflow_name(case_id))
    if checkpoint is None:
        raise RuntimeError(f"No checkpoint found for case {case_id}")
    result = await build_workflow(rt, case_id).run(checkpoint_id=checkpoint.checkpoint_id,
                                                   checkpoint_storage=rt.checkpoints,
                                                   responses={pending["request_id"]: decision})
    return _collect(rt, case_id, result)
