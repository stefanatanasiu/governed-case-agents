"""Decision checks on an application's free text, and the per-case confidence they give (ADR-013, WP-23).

The checklist can only see that a free-text field is blank. Just before the Filing Completeness agent reads a
filing, Microsoft-Decision-1 answers, in one request, whether the claim description states the cause of action (D04)
and whether the evidence description describes evidence (D05). A code whose answer is probably no is proposed to the
agent and shown to the registrar. The agent decides whether to keep it; the checklist stays authoritative.

The same answers give the per-case confidence that the agent's proposal is right on those requirements: for each
question asked, the probability of the answer the agent gave, multiplied together. It feeds earned autonomy
(ADR-003): an agent in post-review mode acts on its own only from the `act` threshold, and a "complete" result below
it goes to a registrar. A probability can withhold autonomy, never grant it; with no decision, a person approves.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ...core.audit import sha256_of
from ...core.decisions import DecisionUnavailable
from .screening import percent

if TYPE_CHECKING:
    from .runtime import Runtime

CHECK_ID = "completeness_checks"
CHECK_ACTOR = {"kind": "system", "id": CHECK_ID, "role": "decision check"}
ANSWERED, SETTLED, UNAVAILABLE = "answered", "settled", "unavailable"


@dataclass(frozen=True)
class CheckQuestion:
    name: str
    code: str
    field: str
    question: dict[str, Any]


@dataclass(frozen=True)
class CheckRules:
    version: str
    questions: tuple[CheckQuestion, ...]
    propose: float
    act: float

    @classmethod
    def from_yaml(cls, path: Path) -> CheckRules:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        section = doc["completeness_checks"]
        propose, act = float(section["thresholds"]["propose"]), float(section["thresholds"]["act"])
        if not (0 < propose < 1 and 0 < act <= 1):
            raise ValueError("The completeness checks' thresholds must lie between 0 and 1")
        questions = tuple(CheckQuestion(name, spec["code"], spec["field"], dict(spec["question"]))
                          for name, spec in section["questions"].items())
        return cls(doc["version"], questions, propose, act)


async def run_checks(rt: Runtime, document: dict[str, Any], rule_codes: Iterable[str]) -> dict[str, Any]:
    """Ask the questions the checklist did not settle. Never raises: on a failure, the confidence is unknown."""
    rules, settled = rt.check_rules, set(rule_codes)
    asked = [q for q in rules.questions if q.code not in settled]
    entry: dict[str, Any] = {
        "at": rt.clock().isoformat(), "decider": rt.decider.name, "question_version": rules.version,
        "thresholds": {"propose": rules.propose, "act": rules.act}, "state_hash": sha256_of(document),
        "codes": {q.name: q.code for q in asked}, "settled_by_rules": sorted(q.code for q in rules.questions
                                                                            if q.code in settled),
        "answers": {}, "proposed": []}
    if not asked:
        return {**entry, "outcome": SETTLED}
    started = time.perf_counter()
    try:
        decisions = await rt.decider.decide(document, {q.name: q.question for q in asked})
        answers = {q.name: decisions.noul(q.name) for q in asked}
    except DecisionUnavailable as exc:
        return {**entry, "outcome": UNAVAILABLE, "reason": str(exc), "seconds": round(time.perf_counter() - started, 3)}
    return {**entry, "outcome": ANSWERED, "answers": answers, "model": decisions.model,
            "proposed": sorted(q.code for q in asked if answers[q.name] < rules.propose),
            "input_tokens": decisions.input_tokens, "output_tokens": decisions.output_tokens,
            "seconds": round(time.perf_counter() - started, 3)}


def proposals(check: dict[str, Any], rt: Runtime) -> list[dict[str, Any]]:
    """The codes proposed to the agent, with the field, the probability and the question that fired."""
    by_name = {q.name: q for q in rt.check_rules.questions}
    return [{"code": by_name[name].code, "field": by_name[name].field, "probability_met": round(p, 4),
             "question": by_name[name].question["instructions"]}
            for name, p in check.get("answers", {}).items() if by_name[name].code in check.get("proposed", [])]


def confidence(check: dict[str, Any] | None, codes: Iterable[str]) -> float | None:
    """The probability that a proposal flagging `codes` is right on the questions asked; None without a decision."""
    if check is None:
        return None
    if check["outcome"] == SETTLED:
        return 1.0
    if check["outcome"] != ANSWERED:
        return None
    flagged, value = set(codes), 1.0
    for name, met in check["answers"].items():
        value *= (1 - met) if check["codes"][name] in flagged else met
    return value


def disagreements(check: dict[str, Any] | None, codes: Iterable[str]) -> list[str]:
    """Where the agent's proposal and the decision check differ, in words, for the registrar."""
    if not check or check["outcome"] != ANSWERED:
        return []
    flagged, notes = set(codes), []
    for name, met in check["answers"].items():
        code = check["codes"][name]
        if code in check["proposed"] and code not in flagged:
            notes.append(f"The decision check proposed {code}, and the agent did not keep it.")
        elif code in flagged and code not in check["proposed"]:
            notes.append(f"The agent added {code}, and the decision check found the requirement met "
                         f"({percent(met)} that it is).")
    return notes


def summary(check: dict[str, Any]) -> str:
    """The decision check in plain words, for the audit trail and the case view."""
    if check["outcome"] == UNAVAILABLE:
        return (f"The decision check on the free text could not run ({check.get('reason')}). The agent cannot act "
                "on its own in this case: a person approves first.")
    met = {check["codes"][name]: p for name, p in check["answers"].items()}
    proposed = check["proposed"]
    if not proposed:
        found = ", ".join(f"{code} {percent(p)}" for code, p in sorted(met.items()))
        return f"A decision check on the free text found these requirements met ({found})."
    parts = "; ".join(f"{code}, {percent(met[code])} that the requirement is met" for code in proposed)
    return f"A decision check on the free text proposed {', '.join(proposed)} to the agent ({parts})."
