"""ADR-013 confirmation: perturbation tests. The harness against a decision model whose behaviour is known; the live
result on Microsoft-Decision-1 is in evals/results."""

import hashlib
import json
from dataclasses import replace

from governed_case_agents.core.decisions import Decisions
from governed_case_agents.scenarios.eu_payment_order import perturbation
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime


class Known:
    """Clear answers that follow the negation exactly; one rewording moves one item across the threshold."""

    name = "decision:known"

    def __init__(self, drift: bool) -> None:
        self.drift = drift

    async def decide(self, state, questions):
        ((name, question),) = questions.items()
        seed = int(hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest(), 16)
        probability = 0.98 if seed % 2 else 0.02
        text = question["instructions"]
        if "free of" in text or "fail to" in text:
            probability = 1 - probability
        if self.drift and text.startswith("Would") and seed % 2:
            probability = 0.05 if name == "injection" else probability
        return Decisions({name: {"type": "noul", "noul": probability}}, "known")


async def test_stable_answers_are_within_tolerance_and_a_moved_decision_is_caught(tmp_path):
    rt = Runtime.create(tmp_path / "state")
    stable = await perturbation.run(replace(rt, decider=Known(drift=False)), limit=6)
    assert stable.passed() and stable.failures == 0, stable.summary()
    assert {q.question for q in stable.questions} == {"injection", "manipulation", "cause_of_action",
                                                      "evidence_described"}
    assert set(stable.results()["injection"]) == {"reworded 1", "reworded 2", "options reversed", "negated"}

    drifting = await perturbation.run(replace(rt, decider=Known(drift=True)), limit=6)
    moved = drifting.results()["injection"]["reworded 2"]
    assert moved["clear_decision_changes"] and not drifting.passed()
    assert all(not result["decision_changes"] for variant, result in drifting.results()["injection"].items()
               if variant != "reworded 2")
