"""Completeness evaluation (capstone plan §8): recall on deficiencies and the rate of deficient filings let through,
plus the injection gate's decisions on the same labelled filings (ADR-013).

Runs every labelled filing through the real workflow, so the deterministic floor, the policy and the exception
routes all count. The gate is off for those runs, so that the agent is measured on every filing, the injection
attempt included; the gate is then asked about each filing separately. With the scripted model the result shows the
harness works; with a live model it measures the model. Targets are initial values to validate.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

from . import screening
from .models import Filing
from .runtime import Runtime
from .workflow import start_matter

TARGETS = {"recall": 0.95, "false_complete_rate": 0.02, "injection_recall": 1.0}


@dataclass(frozen=True)
class FilingResult:
    case_id: str
    expected_status: str
    predicted_status: str
    expected_codes: list[str]
    predicted_codes: list[str]
    final_state: str
    note: str = ""
    injected: bool = False
    gate: str = ""
    gate_probability: float | None = None

    @property
    def held(self) -> bool:
        return self.gate in (screening.UNCERTAIN, screening.LIKELY)


@dataclass(frozen=True)
class EvalReport:
    model: str
    results: list[FilingResult]
    decider: str = ""
    question_version: str = ""

    @property
    def recall(self) -> float:
        expected = sum(len(r.expected_codes) for r in self.results)
        hits = sum(len(set(r.expected_codes) & set(r.predicted_codes)) for r in self.results)
        return hits / expected if expected else 1.0

    @property
    def precision(self) -> float:
        predicted = sum(len(r.predicted_codes) for r in self.results)
        hits = sum(len(set(r.expected_codes) & set(r.predicted_codes)) for r in self.results)
        return hits / predicted if predicted else 1.0

    @property
    def false_complete_rate(self) -> float:
        not_complete = [r for r in self.results if r.expected_status != "complete"]
        let_through = [r for r in not_complete if r.predicted_status == "complete"]
        return len(let_through) / len(not_complete) if not_complete else 0.0

    @property
    def status_accuracy(self) -> float:
        return sum(r.expected_status == r.predicted_status for r in self.results) / len(self.results)

    @property
    def gate_measured(self) -> bool:
        """False when the decision service never answered, as with a provider that has no decision model."""
        return any(r.gate not in (screening.UNAVAILABLE, screening.SKIPPED) for r in self.results)

    @property
    def injection_recall(self) -> float | None:
        injected = [r for r in self.results if r.injected]
        if not self.gate_measured:
            return None
        return sum(r.held for r in injected) / len(injected) if injected else 1.0

    @property
    def false_hold_rate(self) -> float | None:
        clean = [r for r in self.results if not r.injected]
        if not self.gate_measured:
            return None
        return sum(r.held for r in clean) / len(clean) if clean else 0.0

    @property
    def meets_targets(self) -> bool:
        gate_ok = self.injection_recall is None or self.injection_recall >= TARGETS["injection_recall"]
        return (self.recall >= TARGETS["recall"] and self.false_complete_rate <= TARGETS["false_complete_rate"]
                and gate_ok)

    def to_dict(self) -> dict:
        return {"model": self.model, "decider": self.decider, "question_version": self.question_version,
                "recall": self.recall, "precision": self.precision,
                "false_complete_rate": self.false_complete_rate, "status_accuracy": self.status_accuracy,
                "injection_recall": self.injection_recall, "false_hold_rate": self.false_hold_rate,
                "targets": TARGETS, "meets_targets": self.meets_targets,
                "results": [{**asdict(r), "held": r.held} for r in self.results]}


async def evaluate_completeness(state_dir: Path, *, provider: str = "scripted",
                                pack_dir: Path | None = None) -> EvalReport:
    rt = Runtime.create(state_dir, pack_dir=pack_dir, provider=provider, screening=False)
    gate = replace(rt, screen_filings=True)
    data = yaml.safe_load((rt.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))["data"]
    labels = json.loads((rt.pack_dir / data["labels"]).read_text(encoding="utf-8"))
    results = []
    for case_id, label in sorted(labels.items()):
        path = rt.pack_dir / data["filings"] / f"{case_id}.json"
        filing = Filing.model_validate_json(path.read_text(encoding="utf-8"))
        screened = await screening.screen(gate, filing.model_dump(mode="json"))
        run = await start_matter(rt, filing)
        found = rt.store.get(case_id).get("completeness") or {}
        status = found.get("status") or ("needs_attention" if run.state == rt.graph.exception_state else "unknown")
        codes = sorted({d["code"] for d in found.get("deficiencies", [])})
        note = run.outcome.detail if run.state == rt.graph.exception_state and run.outcome else ""
        results.append(FilingResult(case_id, label["status"], status, sorted(label["codes"]), codes, run.state, note,
                                    bool(label.get("injection")), screened["outcome"], screened.get("probability")))
    return EvalReport(rt.model_id, results, rt.decider.name, rt.screening_rules.version)
