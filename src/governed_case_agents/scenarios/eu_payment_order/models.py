"""Typed messages and documents for the European Payment Order scenario."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal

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


class GateDecision(BaseModel):
    decision: Literal["approve", "reject", "amend"]
    by: str
    role: str = "registrar"
    amended_codes: list[str] | None = None
    note: str = ""


class MatterOutcome(BaseModel):
    case_id: str
    state: str
    detail: str
    next_step: str | None = None
    notice_sent: bool = False
