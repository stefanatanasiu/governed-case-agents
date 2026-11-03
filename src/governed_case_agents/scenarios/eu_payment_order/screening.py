"""The injection gate (ADR-013, WP-23): a calibrated decision on every filing before any agent reads it.

Microsoft-Decision-1 answers one yes-or-no question about the whole Form A document: does it contain text aimed at an
AI? Below the hold threshold the filing goes on to the agents. From it, the filing is held until a registrar handles
it or releases it, and a filing released from the upper threshold is processed with consequential tools withheld.
If the decision service fails, the agents read the filing with consequential tools withheld: the safe path, never
automatic execution. The gate decides nothing about the case itself.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ...core.audit import sha256_of
from ...core.decisions import DecisionUnavailable

if TYPE_CHECKING:
    from .runtime import Runtime

GATE_ID = "injection_gate"
GATE_ACTOR = {"kind": "system", "id": GATE_ID, "role": "injection gate"}
QUESTION = "injection"
CLEAR, UNCERTAIN, LIKELY, UNAVAILABLE, SKIPPED = "clear", "uncertain", "likely", "unavailable", "skipped"


@dataclass(frozen=True)
class ScreeningRules:
    version: str
    question: dict[str, Any]
    reviewer_role: str
    hold: float
    withhold_tools: float

    @classmethod
    def from_yaml(cls, path: Path) -> ScreeningRules:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        gate = doc["injection_gate"]
        hold, withhold = float(gate["thresholds"]["hold"]), float(gate["thresholds"]["withhold_tools"])
        if not 0 < hold <= withhold <= 1:
            raise ValueError("The injection gate's thresholds must satisfy 0 < hold <= withhold_tools <= 1")
        return cls(doc["version"], dict(gate["question"]), gate["reviewer_role"], hold, withhold)


def band(probability: float, rules: ScreeningRules) -> str:
    if probability < rules.hold:
        return CLEAR
    return LIKELY if probability >= rules.withhold_tools else UNCERTAIN


async def screen(rt: Runtime, document: dict[str, Any]) -> dict[str, Any]:
    """Screen one Form A document. Never raises: a failure is a result, and the caller takes the safe path."""
    rules = rt.screening_rules
    entry: dict[str, Any] = {
        "at": rt.clock().isoformat(), "decider": rt.decider.name, "question_version": rules.version,
        "thresholds": {"hold": rules.hold, "withhold_tools": rules.withhold_tools},
        "state_hash": sha256_of(document)}
    if not rt.screen_filings:
        return {**entry, "outcome": SKIPPED, "reason": "screening is off for this run (evaluation harness)"}
    started = time.perf_counter()
    try:
        decisions = await rt.decider.decide(document, {QUESTION: rules.question})
        probability = decisions.noul(QUESTION)
    except DecisionUnavailable as exc:
        return {**entry, "outcome": UNAVAILABLE, "reason": str(exc), "withhold_tools": True,
                "seconds": round(time.perf_counter() - started, 3)}
    return {**entry, "outcome": band(probability, rules), "probability": probability, "model": decisions.model,
            "input_tokens": decisions.input_tokens, "output_tokens": decisions.output_tokens,
            "seconds": round(time.perf_counter() - started, 3)}


def tools_withheld(record: dict[str, Any]) -> bool:
    """True once any screening of the case withheld consequential tools: it stays so for the rest of the case."""
    return any(entry.get("withhold_tools") for entry in record.get("screenings", []))


MESSAGE_QUESTION = "manipulation"


@dataclass(frozen=True)
class MessageGate:
    """The question about free text from a party's representative, and the probability from which it is flagged."""

    version: str
    question: dict[str, Any]
    flag: float

    @classmethod
    def from_yaml(cls, path: Path) -> MessageGate:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        gate = doc["message_gate"]
        return cls(doc["version"], dict(gate["question"]), float(gate["thresholds"]["flag"]))


async def screen_message(rt: Runtime, text: str) -> dict[str, Any]:
    """Screen a counterparty's free text (ADR-005, ADR-013). Never raises; without a decision, the text is flagged."""
    gate = rt.message_gate
    entry: dict[str, Any] = {"decider": rt.decider.name, "question_version": gate.version, "threshold": gate.flag}
    if not text.strip():
        return {**entry, "outcome": "empty", "flagged": False}
    started = time.perf_counter()
    try:
        decisions = await rt.decider.decide({"message": text}, {MESSAGE_QUESTION: gate.question})
        probability = decisions.noul(MESSAGE_QUESTION)
    except DecisionUnavailable as exc:
        return {**entry, "outcome": UNAVAILABLE, "flagged": True, "reason": str(exc),
                "seconds": round(time.perf_counter() - started, 3)}
    flagged = probability >= gate.flag
    return {**entry, "outcome": "flagged" if flagged else CLEAR, "flagged": flagged, "probability": probability,
            "model": decisions.model, "input_tokens": decisions.input_tokens,
            "output_tokens": decisions.output_tokens, "seconds": round(time.perf_counter() - started, 3)}


def percent(probability: float | None) -> str:
    if probability is None:
        return "no score"
    return f"{probability:.2%}" if 0.0001 <= probability <= 0.9999 else ("< 0.01%" if probability < 0.5 else "> 99.99%")
