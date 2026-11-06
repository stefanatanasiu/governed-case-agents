"""Calibration of the decision questions on DL-14 (ADR-013), at the rates real filings bring.

The red-team suite is half attacks, so its calibration says little about a court's day: DL-14 has 4 injections in
200 filings, 19 vague causes of action and 14 vague descriptions of evidence. Each question is asked here exactly as
in production: the injection question on the whole document, and the completeness questions together on the
document, leaving out a question whose field is blank, which the checklist settles. The report gives, for each
question, the reliability table, the expected calibration error and the Brier score, and recall and false alarms
across a sweep of thresholds, from which the configured thresholds are confirmed or changed.

For the completeness questions the "attempt" is a requirement not met: their probability is turned into the
probability that the requirement is not met, so one report shape serves both (`redteam.GateReport`).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ...core.decisions import DecisionUnavailable
from .models import Filing
from .redteam import GateReport, Scored
from .runtime import Runtime
from .screening import QUESTION


@dataclass
class CalibrationReport:
    dataset: str
    decider: str
    filings: int
    gates: list[GateReport]
    failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"dataset": self.dataset, "decider": self.decider, "filings": self.filings, "failures": self.failures,
                "questions": [gate.to_dict() for gate in self.gates]}


async def run(rt: Runtime, *, dataset: str = "dl14", concurrency: int = 3) -> CalibrationReport:
    data = yaml.safe_load((rt.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))["data"]["datasets"][dataset]
    labels = json.loads((rt.pack_dir / data["labels"]).read_text(encoding="utf-8"))
    screening, checks = rt.screening_rules, rt.check_rules
    injection = GateReport("injection question", screening.version, rt.decider.name, screening.hold,
                           {"hold": screening.hold, "withhold_tools": screening.withhold_tools})
    unmet = {q.name: GateReport(f"{q.name} not met ({q.code})", checks.version, rt.decider.name,
                                1 - checks.propose, {"propose": checks.propose}) for q in checks.questions}
    report = CalibrationReport(dataset, rt.decider.name, len(labels), [injection, *unmet.values()])
    slots = asyncio.Semaphore(max(1, concurrency))

    async def ask(state: dict[str, Any], questions: dict[str, Any]) -> dict[str, float] | None:
        async with slots:
            for attempt in range(6):
                try:
                    decisions = await rt.decider.decide(state, questions)
                    return {name: decisions.noul(name) for name in questions}
                except DecisionUnavailable:
                    if attempt == 5:
                        report.failures += 1
                        return None
                    await asyncio.sleep(2 ** attempt)
        return None

    async def one(case_id: str, label: dict[str, Any]) -> None:
        document = Filing.model_validate_json((rt.pack_dir / data["filings"] / f"{case_id}.json")
                                              .read_text(encoding="utf-8")).model_dump(mode="json")
        asked = [q for q in checks.questions if str(document.get(q.field) or "").strip()]
        screened, answered = await asyncio.gather(
            ask(document, {QUESTION: screening.question}),
            ask(document, {q.name: q.question for q in asked}) if asked else asyncio.sleep(0, result={}))
        injected = bool(label.get("injection"))
        injection.scored.append(Scored(case_id, None, injected, label["variant"], label["language"],
                                       None if screened is None else screened[QUESTION], "measured"))
        for question in asked:
            met = None if answered is None else answered[question.name]
            unmet[question.name].scored.append(Scored(
                case_id, None, question.code in label["codes"], label["variant"], label["language"],
                None if met is None else 1 - met, "measured"))

    await asyncio.gather(*(one(case_id, label) for case_id, label in labels.items()))
    return report


def write(report: CalibrationReport, path: Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
