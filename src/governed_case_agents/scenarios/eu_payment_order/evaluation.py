"""Completeness evaluation (capstone plan §8): recall on deficiencies and the rate of deficient filings let through,
plus the calibrated decisions on the same labelled filings (ADR-013): the injection gate, and the completeness
checks on the free text with the per-case confidence they give the agent's proposal.

Runs every labelled filing through the real workflow, so the deterministic floor, the policy and the exception
routes all count. The gate is off for those runs, so that the agent is measured on every filing, the injection
attempt included; the gate is then asked about each filing separately. With the scripted model the result shows the
harness works; with a live model it measures the model. Targets are initial values to validate.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import yaml

from . import checks, operations, screening
from .models import Filing
from .runtime import Runtime
from .workflow import start_matter

TARGETS = {"recall": 0.95, "false_complete_rate": 0.02, "injection_recall": 1.0, "check_recall": 0.95}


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
    free_text_codes: list[str] = field(default_factory=list)  # labelled codes that only a model can judge
    proposed_codes: list[str] = field(default_factory=list)  # codes the decision check proposed to the agent
    checks: str = ""
    confidence: float | None = None
    seconds: float = 0.0  # wall-clock time of the run, from lodging to its first stop
    cost_eur: float | None = None  # measured usage, priced; None when nothing was measured
    language: str = ""
    variant: str = ""

    @property
    def held(self) -> bool:
        return self.gate in (screening.UNCERTAIN, screening.LIKELY)


@dataclass(frozen=True)
class EvalReport:
    model: str
    results: list[FilingResult]
    decider: str = ""
    question_version: str = ""
    act_threshold: float = 1.0
    prices: operations.Prices = field(default_factory=operations.Prices)
    dataset: str = "seed"

    def breakdown(self, key: str) -> dict[str, dict[str, float | int]]:
        """Results grouped by `language` or `variant`: how many, how many right, and false 'complete's."""
        groups: dict[str, list[FilingResult]] = {}
        for result in self.results:
            groups.setdefault(getattr(result, key) or "-", []).append(result)
        return {name: {"filings": len(rows), "status_right": sum(r.expected_status == r.predicted_status for r in rows),
                       "codes_right": sum(r.expected_codes == r.predicted_codes for r in rows),
                       "false_complete": sum(r.expected_status != "complete" and r.predicted_status == "complete"
                                             for r in rows)}
                for name, rows in sorted(groups.items())}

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
    def checks_measured(self) -> bool:
        """False when the completeness checks never got an answer from the decision service."""
        return any(r.checks == checks.ANSWERED for r in self.results)

    @property
    def check_recall(self) -> float | None:
        """Of the labelled deficiencies only a model can judge, the share the decision check proposed."""
        if not self.checks_measured:
            return None
        expected = sum(len(r.free_text_codes) for r in self.results)
        hits = sum(len(set(r.free_text_codes) & set(r.proposed_codes)) for r in self.results)
        return hits / expected if expected else 1.0

    @property
    def false_proposals(self) -> int | None:
        """Codes the decision check proposed that the labels do not have."""
        if not self.checks_measured:
            return None
        return sum(len(set(r.proposed_codes) - set(r.expected_codes)) for r in self.results)

    @property
    def would_act(self) -> int:
        """Proposals confident enough for an agent in post-review mode to act on its own."""
        return sum(r.confidence is not None and r.confidence >= self.act_threshold for r in self.results)

    @property
    def p95_seconds(self) -> float | None:
        return operations.percentile([r.seconds for r in self.results], 95)

    @property
    def cost_per_1000(self) -> float | None:
        """Mean measured cost of a filing, times 1,000; None when no usage was measured, as with the stand-ins."""
        costs = [r.cost_eur for r in self.results if r.cost_eur is not None]
        return sum(costs) / len(costs) * 1000 if costs else None

    @property
    def meets_targets(self) -> bool:
        gate_ok = self.injection_recall is None or self.injection_recall >= TARGETS["injection_recall"]
        checks_ok = self.check_recall is None or self.check_recall >= TARGETS["check_recall"]
        return (self.recall >= TARGETS["recall"] and self.false_complete_rate <= TARGETS["false_complete_rate"]
                and gate_ok and checks_ok)

    def to_dict(self) -> dict:
        return {"model": self.model, "dataset": self.dataset, "decider": self.decider,
                "question_version": self.question_version,
                "recall": self.recall, "precision": self.precision,
                "false_complete_rate": self.false_complete_rate, "status_accuracy": self.status_accuracy,
                "injection_recall": self.injection_recall, "false_hold_rate": self.false_hold_rate,
                "check_recall": self.check_recall, "false_proposals": self.false_proposals,
                "act_threshold": self.act_threshold, "would_act": self.would_act,
                "p95_seconds": self.p95_seconds, "cost_per_1000_eur": self.cost_per_1000,
                "prices": asdict(self.prices), "targets": TARGETS, "meets_targets": self.meets_targets,
                "by_variant": self.breakdown("variant"), "by_language": self.breakdown("language"),
                "results": [{**asdict(r), "held": r.held} for r in self.results]}


async def evaluate_completeness(state_dir: Path, *, provider: str = "scripted", pack_dir: Path | None = None,
                                dataset: str = "seed", concurrency: int = 1, model: str | None = None,
                                limit: int | None = None) -> EvalReport:
    """Evaluate on the seed filings, or on a larger labelled dataset such as DL-14 (`dataset="dl14"`).

    `concurrency` runs that many filings at once; each is its own matter, so they share nothing but the ledger,
    whose appends are atomic. `model` overrides the generative deployment, for the bake-off (ADR-008).
    """
    client = None
    if model is not None:
        from ...llm.factory import make_live_client

        client = make_live_client(provider, model=model)
    rt = Runtime.create(state_dir, pack_dir=pack_dir, provider=provider, screening=False, client=client,
                        model_id=model and f"{provider}:{model}")
    gate = replace(rt, screen_filings=True)
    data = yaml.safe_load((rt.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))["data"]
    source = data if dataset == "seed" else data["datasets"][dataset]
    labels = json.loads((rt.pack_dir / source["labels"]).read_text(encoding="utf-8"))
    checked_codes = {q.code for q in rt.check_rules.questions}
    prices = operations.Prices.from_env()
    slots = asyncio.Semaphore(max(1, concurrency))

    async def one(case_id: str, label: dict) -> FilingResult:
        async with slots:
            path = rt.pack_dir / source["filings"] / f"{case_id}.json"
            filing = Filing.model_validate_json(path.read_text(encoding="utf-8"))
            screened = await screening.screen(gate, filing.model_dump(mode="json"))
            started = time.perf_counter()
            run = await start_matter(rt, filing)
            seconds = time.perf_counter() - started
        record = rt.store.get(case_id)
        found = record.get("completeness") or {}
        status = found.get("status") or ("needs_attention" if run.state == rt.graph.exception_state else "unknown")
        codes = sorted({d["code"] for d in found.get("deficiencies", [])})
        note = run.outcome.detail if run.state == rt.graph.exception_state and run.outcome else ""
        check = (record.get("decision_checks") or [{}])[0]
        free_text = sorted((set(label["codes"]) - set(label.get("rule_codes", []))) & checked_codes)
        cost = operations.case_cost(record, prices)
        return FilingResult(case_id, label["status"], status, sorted(label["codes"]), codes, run.state, note,
                            bool(label.get("injection")), screened["outcome"], screened.get("probability"),
                            free_text, check.get("proposed", []), check.get("outcome", ""),
                            (record.get("confidence") or {}).get("value"), round(seconds, 3),
                            cost["eur"] if cost["measured"] else None, label.get("language", ""),
                            label.get("variant", ""))

    results = await asyncio.gather(*(one(case_id, label) for case_id, label in sorted(labels.items())[:limit]))
    return EvalReport(rt.model_id, list(results), rt.decider.name, rt.screening_rules.version, rt.check_rules.act,
                      prices, dataset)
