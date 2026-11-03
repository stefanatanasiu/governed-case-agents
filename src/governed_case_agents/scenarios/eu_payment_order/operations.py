"""Operations metrics (WP-02, plan §9): cost per case, latency per step, waits at gates, overrides and stage times.

They are computed from the case records and the audit trail, which every run writes whether tracing is on or not.
The prices are assumptions until contract prices are known (capstone plan, DL-10); each can be set in the
environment. Only measured usage is priced: the scripted stand-ins and recorded translations cost nothing.
"""

from __future__ import annotations

import math
import os
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from statistics import median
from typing import Any

# Gates where a person decides on something an agent proposed: their decisions measure how often people override.
AGENT_PROPOSAL_GATES = {"form_b_approval": "Form B request", "allocation_approval": "Allocation",
                        "form_e_signature": "Order (Form E)", "hearing_booking": "Hearing booking"}
OVERRIDES = {"reject", "amend", "decline"}


@dataclass(frozen=True)
class Prices:
    """Assumed EUR prices: generative tokens, decision-model tokens and machine-translated characters."""

    generative_per_million_tokens: float = 3.0
    decision_per_million_tokens: float = 0.04  # Microsoft-Decision-1: USD 0.042 per million (ADR-013)
    translation_per_million_characters: float = 9.2  # Azure AI Translator S1 list price, USD 10 [verify]

    @classmethod
    def from_env(cls) -> Prices:
        def read(name: str, default: float) -> float:
            return float(os.environ.get(name, default))

        return cls(read("GCA_PRICE_EUR_PER_MILLION_TOKENS", cls.generative_per_million_tokens),
                   read("GCA_PRICE_EUR_PER_MILLION_DECISION_TOKENS", cls.decision_per_million_tokens),
                   read("GCA_PRICE_EUR_PER_MILLION_CHARACTERS", cls.translation_per_million_characters))


def percentile(values: Iterable[float], q: float) -> float | None:
    """The nearest-rank percentile: the smallest value at or above q% of the values."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(1, math.ceil(q / 100 * len(ordered))) - 1]


def message_screenings(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The message gate's screenings of the parties' free text during hearing scheduling."""
    return [party["screening"] for entry in record.get("hearing_rounds", [])
            for party in entry.get("parties", {}).values() if party.get("screening")]


def decisions_of(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Calibrated decisions actually requested for a case: the injection gate's, the completeness checks' and the
    message gate's. The firms' own agents are the firms' cost, not the court's, so they are not counted."""
    return [entry for entry in [*record.get("screenings", []), *record.get("decision_checks", []),
                                *message_screenings(record)]
            if entry.get("outcome") not in ("skipped", "settled", "empty")]


def case_cost(record: Mapping[str, Any], prices: Prices) -> dict[str, Any]:
    """What a case has cost so far, by kind, from measured usage only."""
    runs = record.get("model_runs", [])
    measured = [run for run in runs if run.get("total_tokens") is not None]
    tokens = sum(run["total_tokens"] for run in measured)
    decisions = decisions_of(record)
    decision_tokens = sum((entry.get("input_tokens") or 0) + (entry.get("output_tokens") or 0) for entry in decisions)
    translation = record.get("translation") or {}
    live = bool(translation) and not str(translation.get("engine", "")).startswith("recorded")
    characters = translation.get("characters", 0) if live else 0
    parts = {"generative": tokens / 1e6 * prices.generative_per_million_tokens,
             "decision": decision_tokens / 1e6 * prices.decision_per_million_tokens,
             "translation": characters / 1e6 * prices.translation_per_million_characters}
    return {"eur": sum(parts.values()), "parts": parts, "tokens": tokens, "decision_tokens": decision_tokens,
            "characters": characters, "runs": len(runs), "measured_runs": len(measured), "decisions": len(decisions),
            "measured": bool(measured) or any(entry.get("input_tokens") is not None for entry in decisions)}


def step_latencies(record: Mapping[str, Any]) -> dict[str, list[float]]:
    """Seconds per step: each agent run by agent, each calibrated decision by kind, and machine translation."""
    steps: dict[str, list[float]] = defaultdict(list)
    for run in record.get("model_runs", []):
        steps[f"agent: {run['agent']}"].append(run["seconds"])
    for entry in record.get("screenings", []):
        if entry.get("seconds") is not None and entry.get("outcome") != "skipped":
            steps["decision: injection gate"].append(entry["seconds"])
    for entry in record.get("decision_checks", []):
        if entry.get("seconds") is not None:
            steps["decision: completeness checks"].append(entry["seconds"])
    for entry in message_screenings(record):
        if entry.get("seconds") is not None:
            steps["decision: message gate"].append(entry["seconds"])
    if (record.get("translation") or {}).get("seconds") is not None:
        steps[f"translation: {record['translation'].get('engine', 'engine')}"].append(record["translation"]["seconds"])
    return steps


def _time(event: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(event["time"])


def gate_waits(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """How long each human gate waited, in court time, from the request to the decision."""
    opened: dict[str, datetime] = {}
    waits = []
    for event in events:
        gate = (event["data"].get("details") or {}).get("gate")
        if event["type"] in ("gca.gate.requested", "gca.security.held") and gate:
            opened[gate] = _time(event)
        elif event["type"] == "gca.gate.decided" and gate in opened:
            waits.append({"gate": gate, "seconds": (_time(event) - opened.pop(gate)).total_seconds(),
                          "role": event["data"]["actor"].get("role")})
    return waits


def overrides(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each human decision on an agent's proposal, and whether the person overrode it.

    A rejection, an amendment or a declined signature overrides the agent; so does a judge's edit to the agent's draft
    before signing, and a post-review finding that the agent was wrong.
    """
    decided, edited = [], False
    for event in events:
        data = event["data"]
        gate = (data.get("details") or {}).get("gate")
        if event["type"] == "gca.draft.edited":
            edited = True
        elif event["type"] == "gca.gate.decided" and gate in AGENT_PROPOSAL_GATES:
            if gate == "hearing_booking" and not (data.get("details") or {}).get("proposal_id"):
                continue  # the court set the date after the last round: no agent proposed it
            overridden = data.get("decision") in OVERRIDES or (gate == "form_e_signature" and edited)
            decided.append({"gate": gate, "decision": data.get("decision"), "overridden": overridden})
            if gate == "form_e_signature":
                edited = False
        elif event["type"] == "gca.review.recorded":
            decided.append({"gate": "post_review", "decision": data.get("decision"),
                            "overridden": data.get("decision") == "incorrect"})
    return decided


def stage_times(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Time spent in each state the case has left, in court time."""
    stays, entered = [], None
    for event in events:
        data = event["data"]
        if event["type"] != "gca.transition":
            continue
        if entered is not None and data.get("from_state") == entered[0]:
            stays.append({"state": entered[0], "seconds": (_time(event) - entered[1]).total_seconds()})
        entered = (data.get("to_state"), _time(event))
    return stays


def negotiations(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each negotiation of a hearing date (ADR-005): the rounds it took, whether the parties agreed or the court set the
    date, and the court time from the first offer to agreement. An adjournment starts a new negotiation."""
    found: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for event in events:
        details = event["data"].get("details") or {}
        if event["type"] == "gca.hearing.offered":
            if current is None or details.get("round") == 1:
                current = {"started": _time(event), "rounds": 0, "outcome": "open", "seconds": None}
                found.append(current)
            # After a registrar rejects a booking, the next round belongs to the same negotiation.
            current.update(rounds=details.get("round") or current["rounds"] + 1, outcome="open", seconds=None)
        elif current is None or current["outcome"] != "open":
            continue
        elif event["type"] == "gca.hearing.resolved" and details.get("slot_id"):
            current.update(outcome="agreed", seconds=(_time(event) - current["started"]).total_seconds())
        elif event["type"] == "gca.gate.requested" and details.get("exception"):
            current["outcome"] = "court_set"
    return [{key: value for key, value in item.items() if key != "started"} for item in found]


@dataclass(frozen=True)
class Distribution:
    name: str
    count: int
    p50: float | None
    p95: float | None


def _distributions(groups: Mapping[str, list[float]]) -> list[Distribution]:
    return [Distribution(name, len(values), median(values) if values else None, percentile(values, 95))
            for name, values in sorted(groups.items())]


def summarize(cases: Mapping[str, tuple[Mapping[str, Any], list[Mapping[str, Any]]]],
              prices: Prices) -> dict[str, Any]:
    """The operations dashboard over every case: `cases` maps each case ID to its record and audit events."""
    costs = {case_id: case_cost(record, prices) for case_id, (record, _) in cases.items()}
    measured = [cost for cost in costs.values() if cost["measured"]]
    steps: dict[str, list[float]] = defaultdict(list)
    waits: dict[str, list[float]] = defaultdict(list)
    stages: dict[str, list[float]] = defaultdict(list)
    decided: list[dict[str, Any]] = []
    for record, events in cases.values():
        for step, values in step_latencies(record).items():
            steps[step].extend(values)
        for wait in gate_waits(events):
            waits[wait["gate"]].append(wait["seconds"])
        for stay in stage_times(events):
            stages[stay["state"]].append(stay["seconds"])
        decided.extend(overrides(events))
    by_gate: dict[str, dict[str, int]] = defaultdict(lambda: {"decided": 0, "overridden": 0})
    for item in decided:
        by_gate[item["gate"]]["decided"] += 1
        by_gate[item["gate"]]["overridden"] += item["overridden"]
    mean = sum(cost["eur"] for cost in measured) / len(measured) if measured else None
    talks = [item for _, events in cases.values() for item in negotiations(events)]
    finished = [item for item in talks if item["outcome"] != "open"]
    adjourned = sum(len(record.get("adjourned") or []) for record, _ in cases.values())
    booked = adjourned + sum(bool(record.get("hearing")) for record, _ in cases.values())
    return {
        "cases": len(cases),
        "by_state": Counter(record["state"] for record, _ in cases.values()),
        "cost": {"per_case": mean, "per_1000": mean * 1000 if mean is not None else None,
                 "total": sum(cost["eur"] for cost in costs.values()), "measured_cases": len(measured),
                 "parts": {part: sum(cost["parts"][part] for cost in costs.values())
                           for part in ("generative", "decision", "translation")},
                 "prices": asdict(prices)},
        "costs": costs,
        "steps": _distributions(steps),
        "waits": _distributions(waits),
        "stages": _distributions(stages),
        "overrides": {"decided": len(decided), "overridden": sum(item["overridden"] for item in decided),
                      "rate": sum(item["overridden"] for item in decided) / len(decided) if decided else None,
                      "by_gate": dict(by_gate)},
        "scheduling": {
            "negotiations": len(talks), "open": len(talks) - len(finished),
            "agreed": sum(item["outcome"] == "agreed" for item in finished),
            "court_set": sum(item["outcome"] == "court_set" for item in finished),
            "rounds": dict(sorted(Counter(item["rounds"] for item in finished).items())),
            "max_rounds": max((item["rounds"] for item in finished), default=None),
            "to_agreement": _distributions({"time to agreement": [
                item["seconds"] for item in finished if item["seconds"] is not None]})[0],
            "booked": booked, "adjourned": adjourned, "adjournment_rate": adjourned / booked if booked else None},
    }
