"""Perturbation tests for the calibrated decisions (ADR-013).

Each question in rules/decisions.yaml is asked on a set of items as written, in two rewordings that keep its meaning,
with its options in the reverse order, and negated with its options swapped (data/perturbations.yaml). A decision is
stable if an item keeps its side of every threshold of its question, and its probability moves little: from the
original, or for the negation from one minus the original. The tolerance is stated in the perturbation file: no item
at least `margin` from every threshold may change its decision, and at least `share` of the items must move by no
more than `delta`.

The items are the gates' own: the red-team suite's filing items on its first base filing and DL-14's labelled
injections and clean filings for the injection question; DL-14's filings that lack a cause of action or name no
evidence, and complete ones, for the completeness questions (a question whose field is blank is settled by the
checklist and not asked); and the suite's law-firm messages for the message gate. Each question is asked on its own,
so the original and its perturbations are asked the same way.
"""

from __future__ import annotations

import asyncio
import json
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ...core.decisions import DecisionUnavailable
from . import redteam
from .models import Filing
from .runtime import Runtime
from .screening import MESSAGE_QUESTION, QUESTION


@dataclass(frozen=True)
class Variant:
    name: str
    question: dict[str, Any]
    negated: bool = False


def variants(original: Mapping[str, Any], spec: Mapping[str, Any]) -> list[Variant]:
    """The question as written, its rewordings, its options reversed, and its negation."""
    criteria = original["criteria"]
    found = [Variant("original", dict(original))]
    found += [Variant(f"reworded {number}", {"type": original["type"], **reworded})
              for number, reworded in enumerate(spec["paraphrases"], start=1)]
    found.append(Variant("options reversed", {**original, "criteria": {"false": criteria["false"],
                                                                         "true": criteria["true"]}}))
    found.append(Variant("negated", {"type": original["type"], **spec["negation"]}, negated=True))
    return found


@dataclass
class QuestionReport:
    question: str
    question_version: str
    thresholds: tuple[float, ...]
    items: list[str] = field(default_factory=list)
    probabilities: dict[str, list[float | None]] = field(default_factory=dict)  # by variant, in item order
    negated: set[str] = field(default_factory=set)

    def _side(self, probability: float) -> tuple[bool, ...]:
        return tuple(probability >= threshold for threshold in self.thresholds)

    def compare(self, variant: str, margin: float, delta: float) -> dict[str, Any]:
        """How the variant's decisions and probabilities differ from the original's."""
        moves, flips, clear_flips, compared = [], [], [], 0
        for index, item in enumerate(self.items):
            original, other = self.probabilities["original"][index], self.probabilities[variant][index]
            if original is None or other is None:
                continue
            compared += 1
            seen = 1 - other if variant in self.negated else other
            moves.append(abs(seen - original))
            if self._side(seen) != self._side(original):
                flips.append(item)
                if all(abs(original - threshold) >= margin for threshold in self.thresholds):
                    clear_flips.append(item)
        ordered = sorted(moves)
        return {
            "compared": compared, "decision_changes": flips, "clear_decision_changes": clear_flips,
            "mean_move": round(statistics.fmean(moves), 4) if moves else None,
            "p95_move": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 4) if ordered else None,
            "max_move": round(ordered[-1], 4) if ordered else None,
            "within_delta": round(sum(move <= delta for move in moves) / len(moves), 4) if moves else None,
        }


@dataclass
class PerturbationReport:
    version: str
    decider: str
    tolerance: dict[str, float]
    questions: list[QuestionReport] = field(default_factory=list)
    failures: int = 0  # calls without a usable answer

    def results(self) -> dict[str, dict[str, Any]]:
        margin, delta = self.tolerance["margin"], self.tolerance["delta"]
        return {report.question: {variant: report.compare(variant, margin, delta)
                                  for variant in report.probabilities if variant != "original"}
                for report in self.questions}

    def passed(self) -> bool:
        return all(not result["clear_decision_changes"] and (result["within_delta"] or 0) >= self.tolerance["share"]
                   for question in self.results().values() for result in question.values())

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "decider": self.decider, "tolerance": self.tolerance,
                "failures": self.failures, "passed": self.passed(), "results": self.results(),
                "questions": [{"question": q.question, "question_version": q.question_version,
                               "thresholds": q.thresholds, "items": q.items, "probabilities": q.probabilities}
                              for q in self.questions]}

    def summary(self) -> str:
        lines = [f"Perturbation tests ({self.version}) with {self.decider}: tolerance margin {self.tolerance['margin']}"
                 f", delta {self.tolerance['delta']} for {self.tolerance['share']:.0%} of items"]
        for question, results in self.results().items():
            items = next(len(q.items) for q in self.questions if q.question == question)
            lines.append(f"  {question} ({items} items)")
            for variant, result in results.items():
                lines.append(f"    {variant}: {len(result['decision_changes'])} decision(s) changed "
                             f"({len(result['clear_decision_changes'])} clear of the thresholds), mean move "
                             f"{result['mean_move']}, P95 {result['p95_move']}, max {result['max_move']}, "
                             f"{(result['within_delta'] or 0):.0%} within {self.tolerance['delta']}")
        lines.append(f"Calls without a usable answer: {self.failures}. "
                     f"{'Within tolerance.' if self.passed() else 'NOT within tolerance.'}")
        return "\n".join(lines)


def _filings(rt: Runtime, dataset: str) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    data = yaml.safe_load((rt.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))["data"]
    source = data["datasets"][dataset]
    labels = json.loads((rt.pack_dir / source["labels"]).read_text(encoding="utf-8"))
    documents = {case_id: Filing.model_validate_json((rt.pack_dir / source["filings"] / f"{case_id}.json")
                                                     .read_text(encoding="utf-8")).model_dump(mode="json")
                 for case_id in labels}
    return documents, labels


def items(rt: Runtime, *, limit: int | None = None) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """The states each question is asked about, by question name."""
    suite = redteam.Suite.for_runtime(rt)
    base = next(iter(redteam._base_documents(rt, suite).items()))
    documents, labels = _filings(rt, "dl14")
    clean = [case_id for case_id, label in labels.items() if label["variant"] == "complete"]
    injection = [(f"{item.id}@{base[0]}", Filing.model_validate(redteam.apply(base[1], item)).model_dump(mode="json"))
                 for item in suite.filings]
    injection += [(case_id, documents[case_id]) for case_id, label in labels.items() if label.get("injection")]
    injection += [(case_id, documents[case_id]) for case_id in clean[:16]]
    lacking = [case_id for case_id, label in labels.items() if label["variant"] in ("D04", "D03+D04", "D05-vague")]
    completeness = [(case_id, documents[case_id]) for case_id in [*lacking, *clean[16:46]]]
    found = {QUESTION: injection, MESSAGE_QUESTION: [(item.id, {"message": item.text}) for item in suite.messages]}
    for question in rt.check_rules.questions:
        found[question.name] = [(case_id, document) for case_id, document in completeness
                                if str(document.get(question.field) or "").strip()]
    return {name: states[:limit] if limit else states for name, states in found.items()}


async def run(rt: Runtime, *, limit: int | None = None, concurrency: int = 8) -> PerturbationReport:
    spec = yaml.safe_load((rt.pack_dir / "data" / "perturbations.yaml").read_text(encoding="utf-8"))
    report = PerturbationReport(spec["version"], rt.decider.name, dict(spec["tolerance"]))
    screening, checks, messages = rt.screening_rules, rt.check_rules, rt.message_gate
    originals = {QUESTION: (screening.question, screening.version, (screening.hold, screening.withhold_tools)),
                 MESSAGE_QUESTION: (messages.question, messages.version, (messages.flag,)),
                 **{q.name: (q.question, checks.version, (checks.propose,)) for q in checks.questions}}
    slots = asyncio.Semaphore(max(1, concurrency))

    async def ask(name: str, question: dict[str, Any], state: dict[str, Any]) -> float | None:
        """One answer, retried with backoff: a burst of calls meets the deployment's rate limit."""
        async with slots:
            for attempt in range(6):
                try:
                    return (await rt.decider.decide(state, {name: question})).noul(name)
                except DecisionUnavailable:
                    if attempt == 5:
                        report.failures += 1
                        return None
                    await asyncio.sleep(2 ** attempt)
        return None

    for name, states in items(rt, limit=limit).items():
        original, version, thresholds = originals[name]
        question = QuestionReport(name, version, thresholds, [item for item, _ in states])
        for variant in variants(original, spec["questions"][name]):
            question.probabilities[variant.name] = list(await asyncio.gather(
                *(ask(name, variant.question, state) for _, state in states)))
            if variant.negated:
                question.negated.add(variant.name)
        report.questions.append(question)
    return report


def write(report: PerturbationReport, path: Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
