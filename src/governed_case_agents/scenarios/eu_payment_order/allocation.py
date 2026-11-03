"""Allocation (ADR-004): who may hear the case, a verifiable draw among them, and the Allocation agent (ceiling L2).

Eligibility and weights are code over a roster snapshot; the draw itself is core/draw.py. The agent reads the
result, explains it in plain language and proposes it to the court president. It has no way to change the pool
or the draw, and its proposal must name the judge the draw selected, or the matter goes to an official.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from agent_framework import Agent, tool
from pydantic import BaseModel

from ...core.middleware import PolicyEnforcementMiddleware

if TYPE_CHECKING:
    from .runtime import Runtime

AGENT_ID = "allocation"
PROMPT_VERSION = "allocation-0.1.0"
AGENT_ACTOR = {"kind": "agent", "id": AGENT_ID, "role": "allocation"}
DRAW_SERVICE = {"kind": "system", "id": "draw-service", "role": "allocation draw"}

INSTRUCTIONS = """\
You are the Allocation agent at a Lithuanian district court. A draw service has already selected a judge for the
case by a verifiable random draw among the eligible judges. You cannot change who was eligible or who was drawn,
and you never choose a judge yourself.

Procedure:
1. Call get_allocation_result for the case you were given.
2. Write a plain-language explanation of three to five sentences for the court president and the parties: how
   many judges were eligible and, in general terms, why the others were not; that each eligible judge's chance
   reflected their current workload; which judge the draw selected and with what chance; and that anyone can check
   the draw with the proof published with the case, because the randomness was published only after the court had
   committed to the list of eligible judges.
3. Call propose_allocation once, with the case ID, the judge ID from the result and your explanation.

Rules:
- Use only facts from get_allocation_result. Name no judge other than the one selected.
- Work only on the case you were given.

Answer with one JSON object and nothing else:
{"case_id": "...", "judge_id": "...", "explanation": "..."}
"""


@dataclass(frozen=True)
class AllocationRules:
    version: str
    procedure: str
    division: str
    workload_target: int
    grounds: dict[str, str]

    @classmethod
    def from_yaml(cls, path: Path) -> AllocationRules:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls(doc["version"], doc["procedure"], doc["division"], int(doc["workload_target"]),
                   dict(doc["rejection_grounds"]))


class AllocationAnswer(BaseModel):
    case_id: str
    judge_id: str
    explanation: str


def judge_label(judge_id: str) -> str:
    return judge_id.replace("judge-", "Judge ")


def _absence(judge: Mapping[str, Any], on: date) -> Mapping[str, Any] | None:
    return next((a for a in judge.get("absent", []) if a["from"] <= on.isoformat() <= a["to"]), None)


def eligibility(roster: Mapping[str, Any], rules: AllocationRules, document: Mapping[str, Any], case_id: str,
                on: date, excluded: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The eligible pool with integer weights, and one row per judge saying why they are in or out.

    `excluded` maps judges the court president rejected for this case to the ground given.
    """
    parties = {(document.get(role) or {}).get("name") for role in ("claimant", "defendant")} - {None}
    rows = []
    for judge in sorted(roster["judges"], key=lambda j: j["judge_id"]):
        judge_id, absence = judge["judge_id"], _absence(judge, on)
        reason = None
        if judge["division"] != rules.division:
            reason = f"Sits in the {judge['division']} division"
        elif rules.procedure not in judge.get("hears", []):
            reason = "Does not hear European payment orders"
        elif absence:
            until = date.fromisoformat(absence["to"])
            reason = f"Absent until {until.day} {until:%b %Y}"
        elif parties & set(judge.get("conflicts", [])):
            reason = "Has declared a conflict with a party"
        elif case_id in judge.get("recusals", []):
            reason = "Recused from this case"
        elif judge_id in excluded:
            reason = f"Rejected by the court president for this case: {rules.grounds[excluded[judge_id]].lower()}"
        weight = max(1, rules.workload_target - int(judge["open_cases"])) if reason is None else 0
        rows.append({"judge_id": judge_id, "label": judge_label(judge_id), "eligible": reason is None,
                     "reason": reason, "open_cases": judge["open_cases"], "weight": weight})
    pool = [{"id": row["judge_id"], "weight": row["weight"]} for row in rows if row["eligible"]]
    return pool, rows


def _reason_group(reason: str) -> str:
    if reason.startswith("Absent"):
        return "absence"
    if "conflict" in reason or "Recused" in reason or "Rejected" in reason:
        return "a conflict, recusal or rejection"
    return "not hearing this kind of case"


def result_facts(allocation: Mapping[str, Any]) -> dict[str, Any]:
    """What the agent may know about a draw: counts and the outcome, never the other judges' identities."""
    bundle, rows = allocation["bundle"], allocation["eligibility"]
    chosen = next(row for row in rows if row["judge_id"] == bundle["outcome"])
    others = Counter(_reason_group(row["reason"]) for row in rows if not row["eligible"])
    entropy = bundle["entropy"]
    return {
        "case_id": bundle["subject"], "draw": bundle["sequence"], "judge_id": bundle["outcome"],
        "judge": chosen["label"], "eligible_judges": bundle["pool_size"], "total_weight": bundle["total_weight"],
        "chance_percent": round(100 * chosen["weight"] / bundle["total_weight"], 1),
        "not_eligible": dict(others),
        "randomness": f"{entropy['source']} round {entropy['round']}, published {entropy['published_at']}",
        "committed_at": bundle["commit"]["time"],
    }


def template_explanation(facts: Mapping[str, Any]) -> str:
    """The explanation the court system writes when the agent is suspended or unavailable."""
    others = sum(facts["not_eligible"].values())
    reasons = ", ".join(f"{count} for {group}" for group, count in sorted(facts["not_eligible"].items()))
    return (f"{facts['judge']} was selected by a verifiable random draw among {facts['eligible_judges']} eligible "
            f"judges of the civil division who hear European payment orders. "
            + (f"{others} other judges were not eligible ({reasons}). " if others else "")
            + f"Each eligible judge's chance reflected their current workload; the selected judge's chance was "
              f"{facts['chance_percent']}%. The randomness ({facts['randomness']}) became public only after the "
              f"court had committed to the list of eligible judges, so anyone can check the draw with the proof "
              f"published with the case.")


def build_tools(rt: Runtime) -> list[Any]:
    @tool(name="get_allocation_result",
          description="Read the result of the allocation draw for a case: counts, the selected judge and the proof.")
    def get_allocation_result(case_id: str) -> str:
        allocations = rt.store.get(case_id).get("allocations", [])
        if not allocations:
            return json.dumps({"error": "no draw has been made for this case"})
        return json.dumps(result_facts(allocations[-1]), ensure_ascii=False)

    @tool(name="propose_allocation",
          description="Propose the drawn judge to the court president, with a plain-language explanation.")
    def propose_allocation(case_id: str, judge_id: str, explanation: str) -> str:
        return json.dumps({"status": "proposed", "judge_id": judge_id})

    return [get_allocation_result, propose_allocation]


def build_agent(rt: Runtime) -> tuple[Agent, PolicyEnforcementMiddleware]:
    guard = PolicyEnforcementMiddleware(engine=rt.engine, audit=rt.audit, store=rt.store, agent_id=AGENT_ID,
                                        versions=rt.versions(AGENT_ID))
    agent = Agent(rt.client, INSTRUCTIONS, name=AGENT_ID, description="Explains and proposes allocation draws",
                  tools=build_tools(rt), middleware=[guard])
    return agent, guard


def parse_answer(text: str, case_id: str) -> AllocationAnswer:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        raise ValueError("the answer contains no JSON object")
    answer = AllocationAnswer.model_validate_json(match.group(0))
    if answer.case_id != case_id:
        raise ValueError("the answer is about another case")
    return answer
