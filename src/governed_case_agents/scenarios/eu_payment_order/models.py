"""Typed messages and documents for the European Payment Order scenario."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Party(BaseModel):
    name: str | None = None
    address: str | None = None
    country: str | None = None


class Interest(BaseModel):
    demanded: bool = False
    rate_percent: Decimal | None = None
    basis: str | None = None
    from_date: date | None = None


class Filing(BaseModel):
    """An EPO application (Form A), reduced to the fields the first slice checks."""

    filing_id: str
    court: str
    court_country: str = "LT"
    language: str = "en"
    claimant: Party
    defendant: Party
    jurisdiction_ground: str | None = None
    principal_amount: Decimal | None = None
    currency: str | None = None
    interest: Interest = Field(default_factory=Interest)
    claim_description: str | None = None
    evidence_description: str | None = None
    declaration_signed: bool = False
    signed_on: date | None = None


class Deficiency(BaseModel):
    code: str
    field: str
    detail: str
    source: Literal["rule", "model"]


class CompletenessStatus(StrEnum):
    COMPLETE = "complete"
    DEFICIENT = "deficient"
    REFER_TO_JUDGE = "refer_to_judge"


class CompletenessResult(BaseModel):
    case_id: str
    status: CompletenessStatus
    deficiencies: list[Deficiency] = Field(default_factory=list)
    summary: str = ""


class MatterRef(BaseModel):
    case_id: str


class GateRequest(BaseModel):
    """What a human sees at a gate: the proposal, its preview and any security flags."""

    case_id: str
    gate: str
    role: str
    proposal_id: str
    deficiency_codes: list[str]
    notice_preview: str
    summary: str
    security_events: int = 0
    confidence: float | None = None  # per-case confidence that the proposal is right (ADR-013); None if unknown


class GateDecision(BaseModel):
    decision: Literal["approve", "reject", "amend"]
    by: str
    role: str = "registrar"
    amended_codes: list[str] | None = None
    note: str = ""


class RectificationRequest(BaseModel):
    """The wait at AwaitingRectification (ADR-001, timer). The claimant's reply or the court clock ends it."""

    case_id: str
    gate: str = "rectification"
    role: str = "claimant"
    codes: list[str]
    sent_at: str
    deadline: str


class RectificationEvent(BaseModel):
    kind: Literal["rectified", "time_limit_passed"]
    document: Filing | None = None


class SignatureRequest(BaseModel):
    """What a judge sees at a signature gate: an order drafted by code from the case record (Form D or Form G)."""

    case_id: str
    gate: str = "form_d_signature"
    role: str = "judge"
    draft_id: str
    draft: str
    codes: list[str] = Field(default_factory=list)
    summary: str


class SignatureDecision(BaseModel):
    decision: Literal["sign", "decline"]
    by: str
    role: str = "judge"
    note: str = ""


RejectionGround = Literal["conflict_of_interest", "recusal", "legal_incompatibility", "unavailability"]


class AllocationRequest(BaseModel):
    """What the court president sees: the drawn judge, the explanation and the proof of the draw."""

    case_id: str
    gate: str = "allocation_approval"
    role: str = "court_president"
    sequence: int
    judge_id: str
    judge_label: str
    explanation: str
    explanation_source: Literal["model", "template"]
    proposal_id: str | None = None
    pool_size: int
    chance_percent: float
    entropy_source: str
    entropy_round: int


class AllocationDecision(BaseModel):
    """Approve, or reject on a ground from the closed list. A rejection is never a re-roll: it starts a new draw."""

    decision: Literal["approve", "reject"]
    by: str
    role: str = "court_president"
    ground: RejectionGround | None = None
    note: str = ""


class OrderRequest(BaseModel):
    """What the assigned judge sees: the draft order, each field's source, and the verifier's and critic's reports."""

    case_id: str
    gate: str = "form_e_signature"
    role: str = "judge"
    judge_id: str
    draft_id: str
    draft: str
    fields: list[dict[str, Any]]
    claim_summary: str
    citations: list[str]
    checks: list[dict[str, Any]]
    critic_model: str
    rounds: int = 1


class OrderDecision(BaseModel):
    """Sign, after confirming every critical field, or decline. An edited description is kept as a diff."""

    decision: Literal["sign", "decline"]
    by: str
    role: str = "judge"
    confirmed: list[str] = Field(default_factory=list)
    claim_summary: str | None = None
    note: str = ""


class ServiceRequest(BaseModel):
    """The wait for service on the defendant (simulated: in production, e-delivery or postal service confirms it)."""

    case_id: str
    gate: str = "service"
    role: str = "court system"
    issued_at: str


class ServiceEvent(BaseModel):
    served_at: str | None = None


class OppositionRequest(BaseModel):
    """The opposition period (Article 16(2)). A statement of opposition or the court clock ends it."""

    case_id: str
    gate: str = "opposition"
    role: str = "defendant"
    served_at: str
    deadline: str


class OppositionEvent(BaseModel):
    kind: Literal["opposed", "time_limit_passed"]
    statement: str = ""
    # The defendant's representative for the hearing: a firm's agent in calendars.json, "portal" for none, or the
    # scenario's default when not given.
    representative: str | None = None


class SlotAnswerEntry(BaseModel):
    slot_id: str
    available: bool
    reason: str | None = None
    rank: int | None = Field(default=None, ge=1, le=9)


class ResponsesRequest(BaseModel):
    """A hearing offer waits for a party who answers through the portal, until the response window closes."""

    case_id: str
    gate: str = "hearing_responses"
    role: str = "party"
    round: int
    deadline: str
    waiting_for: list[str]


class ResponsesEvent(BaseModel):
    kind: Literal["answered", "time_limit_passed"]
    party: str | None = None
    answers: list[SlotAnswerEntry] = Field(default_factory=list)
    message: str = Field(default="", max_length=2000)


class BookingRequest(BaseModel):
    """The proposed hearing booking, for the registrar (ADR-005): the solver's slot, and the agent's explanation."""

    case_id: str
    gate: str = "hearing_booking"
    role: str = "registrar"
    proposal_id: str | None = None
    slot: dict[str, Any]
    slot_id: str
    explanation: str
    round: int
    exception: bool = False  # no common slot after the last round: the court sets the date


class BookingDecision(BaseModel):
    decision: Literal["approve", "reject"]
    by: str
    role: str = "registrar"
    note: str = ""


class HearingRequest(BaseModel):
    """A booked hearing waits: a party may ask for an adjournment, or the judge records that it was held."""

    case_id: str
    gate: str = "hearing"
    role: str = "judge"
    slot_id: str
    starts_at: str


class HearingEvent(BaseModel):
    kind: Literal["adjournment_requested", "held"]
    party: str | None = None
    reason: str = Field(default="", max_length=1000)
    by: str = ""
    role: str = ""


class AdjournmentRequest(BaseModel):
    """A drafted adjournment order. Postponing a hearing is a judicial decision: only a judge signs it."""

    case_id: str
    gate: str = "adjournment_signature"
    role: str = "judge"
    draft_id: str
    draft: str
    judge_id: str | None = None


class AdjournmentDecision(BaseModel):
    decision: Literal["sign", "decline"]
    by: str
    role: str = "judge"


class ScreeningRequest(BaseModel):
    """A filing the injection gate held before any agent read it. The reviewer releases it or handles it."""

    case_id: str
    gate: str = "screening"
    role: str = "registrar"
    band: Literal["uncertain", "likely"]
    probability: float
    model: str
    question_version: str


class ScreeningDecision(BaseModel):
    decision: Literal["release", "handle"]
    by: str
    role: str = "registrar"
    note: str = ""


class AdmissibilityRequest(BaseModel):
    """A possible ground for rejection goes to a judge: only a judge decides on admissibility."""

    case_id: str
    gate: str = "admissibility"
    role: str = "judge"
    codes: list[str]
    summary: str


class AdmissibilityDecision(BaseModel):
    decision: Literal["admissible", "inadmissible"]
    by: str
    role: str = "judge"
    note: str = ""


class Takeover(BaseModel):
    """An official takes over a matter passed to them and records the outcome of their own check."""

    case_id: str
    outcome: Literal["complete", "form_b", "refer", "redraft"]
    codes: list[str] = Field(default_factory=list)
    by: str
    role: str = "registrar"


class MatterOutcome(BaseModel):
    case_id: str
    state: str
    detail: str
    next_step: str | None = None
    notice_sent: bool = False


def apply_corrections(document: dict[str, Any], corrections: dict[str, Any]) -> dict[str, Any]:
    """A copy of a Form A document with corrections applied; nested parts such as a party are merged."""
    corrected = dict(document)
    for key, value in corrections.items():
        corrected[key] = {**(corrected.get(key) or {}), **value} if isinstance(value, dict) else value
    return corrected
