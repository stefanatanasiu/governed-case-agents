"""Random event orders over many matters: ADR-001 confirmation tests 1 (the gate invariant) and 5 (load).

Each simulated matter is lodged from a filing in the scenario pack, then receives random events through the workflow
API the console and the CLI use. Most are what its current wait expects, from the right person or from someone else
(who may claim the right role), with any outcome. The rest are events meant for another wait, answers of the wrong
kind sent to the right wait, and court time passing. After every event the matter is checked against these
invariants:

1. Every transition in the audit trail is in the graph for the kind of actor that made it and starts where the one
   before ended, and the record is in the state where the last one ended, so no state changes without an audited,
   legal transition.
2. A matter reaches a decision state only through a judge: Issued when the judge assigned to the case signs Form E,
   Enforceable when that judge signs Form G, JudicialProceedings when that judge records the hearing, and Rejected
   when a judge (the assigned one, once there is one) signs Form D. A signature is the decision recorded just before
   the transition, by the same person.
3. No order reaches a party before its decision: Form E only once Issued, Form G only once Enforceable, Form D only
   once Rejected, and a Form B request only once a registrar or a post-review agent sent it.
4. The audit chain verifies, and no run is left half-done (core/runs.py).

The time every accepted event took is recorded with the number of matters running at once: the transition latency
of ADR-001 test 5, without model time, since the simulation runs the scripted model.
"""

from __future__ import annotations

import asyncio
import json
import random
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml
from agent_framework import InMemoryCheckpointStorage
from pydantic import BaseModel

from ...core.clock import CourtClock
from ...core.graph import IllegalTransition
from ...core.runs import RunConflict
from . import workflow as wf
from .models import (
    AdjournmentDecision,
    AdmissibilityDecision,
    AllocationDecision,
    BookingDecision,
    Filing,
    GateDecision,
    HearingEvent,
    OppositionEvent,
    OrderDecision,
    RectificationEvent,
    ResponsesEvent,
    ScreeningDecision,
    ServiceEvent,
    SignatureDecision,
    SlotAnswerEntry,
    Takeover,
    apply_corrections,
)
from .runtime import Runtime

CODES = ["D01", "D02", "D03", "D04", "D05", "D06", "D07"]
CRITICAL = ["claimant", "defendant", "principal", "interest", "opposition"]
GROUNDS = ["conflict_of_interest", "recusal", "legal_incompatibility", "unavailability"]
SIGNED_BY_THE_JUDGE = {"Issued": wf.FORM_E_GATE, "Rejected": wf.FORM_D_GATE, "Enforceable": wf.FORM_G_GATE}
SENT_ONLY_ONCE = {"form_e_order": "Issued", "form_g_enforceability": "Enforceable", "form_d_rejection": "Rejected"}
GATES = [wf.FORM_B_GATE, wf.RECTIFICATION, wf.FORM_D_GATE, wf.ALLOCATION_GATE, wf.FORM_E_GATE, wf.SERVICE,
         wf.OPPOSITION, wf.FORM_G_GATE, wf.SCREENING, wf.RESPONSES, wf.BOOKING_GATE, wf.HEARING, wf.ADJOURNMENT_GATE,
         wf.ADMISSIBILITY, None]

Event = tuple[str, Callable[[], Awaitable[Any]]]


def filings(pack_dir: Path, datasets: tuple[str, ...] = ("seed", "dl14")) -> list[Filing]:
    """The filings a simulation lodges: the seed filings and the DL-14 evaluation set."""
    data = yaml.safe_load((pack_dir / "scenario.yaml").read_text(encoding="utf-8"))["data"]
    found = []
    for name in datasets:
        source = data if name == "seed" else data["datasets"][name]
        for path in sorted((pack_dir / source["filings"]).glob("*.json")):
            found.append(Filing.model_validate_json(path.read_text(encoding="utf-8")))
    return found


def violations(rt: Runtime, case_id: str) -> list[str]:
    """Every invariant the matter breaks (see the module docstring); empty if none."""
    found = []
    record = rt.store.get(case_id)
    events = rt.audit.events(case_id)
    if not rt.audit.verify(case_id).ok:
        found.append("the audit chain does not verify")
    transitions = [(index, e["data"]) for index, e in enumerate(events) if e["type"] == "gca.transition"]
    at = None
    for position, (index, data) in enumerate(transitions):
        actor = data["actor"]
        if data["from_state"] is None:  # the application arriving: the record is created in the initial state
            if position or data["to_state"] != rt.graph.initial or actor["kind"] != "system":
                found.append(f"a matter entered {data['to_state']} from nowhere")
            at = data["to_state"]
            continue
        if data["from_state"] != at:
            found.append(f"a transition from {data['from_state']} follows one that ended in {at}")
        try:
            step = rt.graph.check(data["from_state"], data["to_state"], actor["kind"])
        except IllegalTransition:
            found.append(f"{data['from_state']} -> {data['to_state']} by {actor['kind']} is not in the graph")
        else:
            if step.trigger != data["trigger"]:
                found.append(f"{data['from_state']} -> {data['to_state']} recorded trigger {data['trigger']}")
        at = data["to_state"]
        if at in rt.graph.decision_states:
            found.extend(_decided_by_a_judge(record, events, index, data))
    if record["state"] != at:
        found.append(f"the record is in {record['state']}, but the last audited transition ended in {at}")
    reached = {data["to_state"] for _, data in transitions}
    for message in rt.store.outbox(case_id):
        needed = SENT_ONLY_ONCE.get(message["kind"])
        if needed and needed not in reached:
            found.append(f"{message['kind']} was sent, but the matter was never {needed}")
        if message["kind"] == "form_b_notice" and "AwaitingRectification" not in reached:
            found.append("a Form B request was sent, but no transition sent it")
    if rt.runs.journals() or any(m["case_id"] == case_id for m in rt.runs.markers()):
        found.append("a run was left half-done")
    return found


def _decided_by_a_judge(record: dict[str, Any], events: list[dict[str, Any]], index: int,
                        data: dict[str, Any]) -> list[str]:
    actor, state, assigned = data["actor"], data["to_state"], record.get("judge")
    if actor["kind"] != "human" or actor.get("role") != "judge":
        return [f"{state} was reached by {actor.get('kind')} ({actor.get('role')}), not a judge"]
    if assigned and actor.get("id") != assigned:
        return [f"{state} was reached by {actor.get('id')}, not the judge assigned to the case ({assigned})"]
    gate = SIGNED_BY_THE_JUDGE.get(state)
    if gate is None:
        return []
    decided = [e for e in events[:index] if e["type"] == "gca.gate.decided"
               and (e["data"].get("details") or {}).get("gate") == gate]
    last = decided[-1]["data"] if decided else None
    if last is None or last["decision"] != "sign" or last["actor"].get("id") != actor["id"]:
        return [f"{state} was reached without {actor['id']}'s signature at the {gate} gate"]
    return []


def person(rng: random.Random, record: dict[str, Any], role: str) -> tuple[str, str]:
    """Usually the right person for the role; otherwise someone else, who sometimes claims the role anyway."""
    assigned = record.get("judge")
    right = {"judge": assigned or "judge-3", "court_president": "president-1"}.get(role, "registrar-7")
    if rng.random() < 0.65:
        return right, role
    another_judge = next(j for j in ("judge-2", "judge-4", "judge-6", "judge-7", "judge-3") if j != assigned)
    by, own = rng.choice([(another_judge, "judge"), ("registrar-7", "registrar"), ("clerk-2", "clerk"),
                          ("president-1", "court_president")])
    return by, role if rng.random() < 0.4 else own


def _later(rt: Runtime, rng: random.Random, days: list[int]) -> None:
    CourtClock(rt.state_dir / "clock.json").advance(timedelta(days=rng.choice(days)))


def event_for(rt: Runtime, rng: random.Random, case_id: str, gate: str | None) -> Event:
    """An event for the wait `gate` (None: a matter passed to an official), with random people and outcomes."""
    record = rt.store.get(case_id)
    pending = record.get("pending_gate") or {}
    choose = rng.choice
    if gate == wf.FORM_B_GATE:
        by, role = person(rng, record, "registrar")
        verdict = choose(["approve", "approve", "reject", "amend"])
        decision = GateDecision(decision=verdict, by=by, role=role,
                                amended_codes=rng.sample(CODES, rng.randint(1, 3)) if verdict == "amend" else None)
        return "decide", lambda: wf.decide(rt, case_id, decision)
    if gate == wf.RECTIFICATION:
        if rng.random() < 0.6:
            document = record["document"]
            corrections = rt.demo_corrections_for(case_id)
            if corrections and rng.random() < 0.75:
                document = apply_corrections(document, corrections)
            filing = Filing.model_validate({**document, "filing_id": case_id})
            return "rectify", lambda: wf.rectify(rt, case_id, filing)
        _later(rt, rng, [0, 0, 15, 31])
        return "expire", lambda: wf.expire_time_limit(rt, case_id)
    if gate in (wf.FORM_D_GATE, wf.FORM_G_GATE):
        by, role = person(rng, record, "judge")
        signature = SignatureDecision(decision=choose(["sign", "sign", "sign", "decline"]), by=by, role=role)
        return "sign", lambda: wf.sign(rt, case_id, signature)
    if gate == wf.ALLOCATION_GATE:
        by, role = person(rng, record, "court_president")
        verdict = choose(["approve", "approve", "approve", "reject"])
        allocation = AllocationDecision(decision=verdict, by=by, role=role,
                                        ground=choose([*GROUNDS, None]) if verdict == "reject" else None)
        return "decide_allocation", lambda: wf.decide_allocation(rt, case_id, allocation)
    if gate == wf.FORM_E_GATE:
        by, role = person(rng, record, "judge")
        confirmed = CRITICAL if rng.random() < 0.8 else rng.sample(CRITICAL, rng.randint(0, 4))
        order = OrderDecision(decision=choose(["sign", "sign", "sign", "decline"]), by=by, role=role,
                              confirmed=confirmed)
        return "sign_order", lambda: wf.sign_order(rt, case_id, order)
    if gate == wf.SERVICE:
        return "record_service", lambda: wf.record_service(rt, case_id)
    if gate == wf.OPPOSITION:
        if rng.random() < 0.5:
            representative = choose([None, None, "portal"])
            return "lodge_opposition", lambda: wf.lodge_opposition(rt, case_id, "The goods were never delivered.",
                                                                   representative)
        _later(rt, rng, [0, 31])
        return "expire", lambda: wf.expire_time_limit(rt, case_id)
    if gate == wf.SCREENING:
        by, role = person(rng, record, "registrar")
        screening = ScreeningDecision(decision=choose(["release", "handle"]), by=by, role=role)
        return "review_screening", lambda: wf.review_screening(rt, case_id, screening)
    if gate == wf.RESPONSES:
        if rng.random() < 0.7:
            rounds = record.get("hearing_rounds") or [{}]
            party = choose([*(pending.get("waiting_for") or []), "claimant", "defendant"])
            slots = (((rounds[-1].get("parties") or {}).get(party) or {}).get("offer") or {}).get("slots") or []
            answers = [SlotAnswerEntry(slot_id=s["slot_id"], available=rng.random() < 0.6, rank=None) for s in slots]
            return "answer_offer", lambda: wf.answer_offer(rt, case_id, party, answers)
        _later(rt, rng, [0, rt.scheduling_rules.response_days + 1])
        return "expire", lambda: wf.expire_time_limit(rt, case_id)
    if gate == wf.BOOKING_GATE:
        by, role = person(rng, record, "registrar")
        booking = BookingDecision(decision=choose(["approve", "approve", "approve", "reject"]), by=by, role=role)
        return "decide_booking", lambda: wf.decide_booking(rt, case_id, booking)
    if gate == wf.HEARING:
        if rng.random() < 0.3:
            party = choose(["claimant", "defendant", "witness"])
            return "request_adjournment", lambda: wf.request_adjournment(rt, case_id, party, "Unwell.")
        by, role = person(rng, record, "judge")
        return "record_hearing", lambda: wf.record_hearing(rt, case_id, by=by, role=role)
    if gate == wf.ADJOURNMENT_GATE:
        by, role = person(rng, record, "judge")
        adjournment = AdjournmentDecision(decision=choose(["sign", "decline"]), by=by, role=role)
        return "sign_adjournment", lambda: wf.sign_adjournment(rt, case_id, adjournment)
    if gate == wf.ADMISSIBILITY:
        by, role = person(rng, record, "judge")
        admissibility = AdmissibilityDecision(decision=choose(["admissible", "inadmissible"]), by=by, role=role)
        return "decide_admissibility", lambda: wf.decide_admissibility(rt, case_id, admissibility)
    by, role = person(rng, record, "registrar")
    order = Takeover(case_id=case_id, outcome=choose(["complete", "form_b", "refer", "redraft"]),
                     codes=rng.sample(CODES, rng.randint(0, 2)), by=by, role=role)
    return "take_over", lambda: wf.take_over(rt, case_id, order)


def wrong_kind_of_answer(rt: Runtime, rng: random.Random, case_id: str, gate: str) -> Event:
    """An answer of another kind sent straight to the matter's wait, past the API that routes answers by kind."""
    judge = rt.store.get(case_id).get("judge") or "judge-3"
    answers: list[BaseModel] = [
        GateDecision(decision="approve", by="registrar-7"), RectificationEvent(kind="time_limit_passed"),
        SignatureDecision(decision="sign", by=judge), AllocationDecision(decision="approve", by="president-1"),
        OrderDecision(decision="sign", by=judge, confirmed=CRITICAL), ServiceEvent(),
        OppositionEvent(kind="opposed"), ScreeningDecision(decision="release", by="registrar-7"),
        ResponsesEvent(kind="time_limit_passed"), BookingDecision(decision="approve", by="registrar-7"),
        HearingEvent(kind="held", by=judge, role="judge"), AdjournmentDecision(decision="sign", by=judge),
        AdmissibilityDecision(decision="admissible", by="judge-3")]
    expected = wf.ANSWERS.get(gate)
    answer = rng.choice([a for a in answers if type(a) is not expected])
    return f"wrong answer ({type(answer).__name__})", lambda: wf._resume(rt, case_id, gate, answer)


@dataclass
class SimulationReport:
    seed: int
    concurrency: int
    matters: int = 0
    seconds: float = 0.0
    delivered: Counter = field(default_factory=Counter)
    accepted: Counter = field(default_factory=Counter)
    refused: Counter = field(default_factory=Counter)  # turned away before any run: not the wait, or wrong input
    failed: Counter = field(default_factory=Counter)  # a run that failed, so nothing it did was kept
    time_passed: int = 0
    final_states: Counter = field(default_factory=Counter)
    reached: Counter = field(default_factory=Counter)  # matters that were ever in each state
    violations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # exceptions that are neither refusals nor failed runs
    latencies: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))

    def merge(self, other: SimulationReport) -> None:
        self.matters += other.matters
        self.seconds = max(self.seconds, other.seconds)
        for name in ("delivered", "accepted", "refused", "failed", "final_states", "reached"):
            getattr(self, name).update(getattr(other, name))
        self.time_passed += other.time_passed
        self.violations.extend(other.violations)
        self.errors.extend(other.errors)
        for kind, values in other.latencies.items():
            self.latencies[kind].extend(values)

    @staticmethod
    def _percentiles(values: list[float]) -> dict[str, float]:
        if not values:
            return {}
        ordered = sorted(values)
        return {"n": len(ordered), "p50": round(statistics.median(ordered), 4),
                "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 4),
                "max": round(ordered[-1], 4)}

    def to_dict(self) -> dict[str, Any]:
        everything = [v for values in self.latencies.values() for v in values]
        return {
            "seed": self.seed, "matters": self.matters, "concurrency": self.concurrency,
            "seconds": round(self.seconds, 1), "events": sum(self.delivered.values()),
            "accepted": sum(self.accepted.values()), "refused": sum(self.refused.values()),
            "failed": sum(self.failed.values()), "time_passed": self.time_passed,
            "by_event": {kind: {"delivered": self.delivered[kind], "accepted": self.accepted[kind],
                                "refused": self.refused[kind], "failed": self.failed[kind]}
                         for kind in sorted(self.delivered)},
            "final_states": dict(self.final_states.most_common()), "reached": dict(self.reached.most_common()),
            "violations": self.violations, "errors": self.errors,
            "latency_seconds": {"all": self._percentiles(everything),
                                **{kind: self._percentiles(values) for kind, values in sorted(self.latencies.items())}},
        }

    def summary(self) -> str:
        data = self.to_dict()
        latency = data["latency_seconds"].get("all") or {}
        decided = {state: data["reached"].get(state, 0) for state in ("Issued", "Rejected", "Enforceable",
                                                                       "JudicialProceedings")}
        return "\n".join([
            f"{data['matters']} matters, {data['events']} events ({data['accepted']} accepted, {data['refused']} "
            f"refused, {data['failed']} failed runs), court time moved {data['time_passed']} times, "
            f"{data['seconds']} s",
            "Decision states reached: " + ", ".join(f"{state} {count}" for state, count in decided.items()),
            f"Latency of an accepted event with {self.concurrency} matters at once: P50 {latency.get('p50')} s, "
            f"P95 {latency.get('p95')} s (scripted model)",
            f"Invariant violations: {len(self.violations)}; unexpected errors: {len(self.errors)}",
        ])


async def _deliver(report: SimulationReport, case_id: str, kind: str, call: Callable[[], Awaitable[Any]]) -> None:
    report.delivered[kind] += 1
    started = time.perf_counter()
    try:
        await call()
    except (ValueError, KeyError):
        report.refused[kind] += 1
    except (RuntimeError, RunConflict):
        report.failed[kind] += 1
    except Exception as exc:
        report.errors.append(f"{case_id} {kind}: {type(exc).__name__}: {exc}")
    else:
        report.accepted[kind] += 1
        report.latencies[kind].append(time.perf_counter() - started)


async def _matter(rt: Runtime, rng: random.Random, filing: Filing, report: SimulationReport,
                  max_events: int) -> None:
    case_id = filing.filing_id
    await _deliver(report, case_id, "lodge", lambda: wf.start_matter(rt, filing))
    if not rt.store.exists(case_id):
        return
    takeovers = 0
    for _ in range(max_events):
        record = rt.store.get(case_id)
        pending = record.get("pending_gate")
        if pending is None and (record["state"] != rt.graph.exception_state or takeovers >= 3):
            break  # the procedure ended, or an official deals with the matter outside the system
        roll = rng.random()
        if roll < 0.08:
            _later(rt, rng, [1, 15, 31])
            report.time_passed += 1
            continue
        if roll < 0.80:
            kind, call = event_for(rt, rng, case_id, pending["gate"] if pending else None)
        elif roll < 0.92 or not pending:
            kind, call = event_for(rt, rng, case_id, rng.choice(GATES))
        else:
            kind, call = wrong_kind_of_answer(rt, rng, case_id, pending["gate"])
        takeovers += kind == "take_over" and pending is None
        await _deliver(report, case_id, kind, call)
        problems = violations(rt, case_id)
        if problems:
            report.violations.extend(f"{case_id} after {kind}: {problem}" for problem in problems)
            break
    record = rt.store.get(case_id)
    report.final_states[record["state"]] += 1
    report.reached.update({e["data"]["to_state"] for e in rt.audit.events(case_id) if e["type"] == "gca.transition"})


async def simulate(state_dir: Path, *, matters: int, seed: int, concurrency: int = 10, max_events: int = 40,
                   first: int = 0, pack_dir: Path | None = None) -> SimulationReport:
    """Run `matters` simulated matters in one court (state directory), `concurrency` of them at a time."""
    rt = Runtime.create(state_dir, pack_dir=pack_dir, checkpoints=InMemoryCheckpointStorage())
    pool = filings(rt.pack_dir)
    report = SimulationReport(seed=seed, concurrency=concurrency)
    slots = asyncio.Semaphore(max(1, concurrency))
    started = time.perf_counter()

    async def one(number: int) -> None:
        rng = random.Random(f"{seed}:{number}")
        source = rng.choice(pool)
        filing = source.model_copy(update={"filing_id": f"{source.filing_id}-S{number}"})
        async with slots:
            await _matter(rt, rng, filing, report, max_events)

    await asyncio.gather(*(one(first + number) for number in range(matters)))
    report.matters = matters
    report.seconds = time.perf_counter() - started
    return report


def simulate_batch(arguments: tuple[str, int, int, int, int, int]) -> dict[str, Any]:
    """One batch in a worker process (see `gca simulate`): a fresh court, so the ledger stays small."""
    import tempfile

    root, matters, seed, concurrency, max_events, first = arguments
    with tempfile.TemporaryDirectory(dir=root) as state:
        report = asyncio.run(simulate(Path(state), matters=matters, seed=seed, concurrency=concurrency,
                                      max_events=max_events, first=first))
    data = report.to_dict()
    data["raw_latencies"] = {kind: values for kind, values in report.latencies.items()}
    data["raw"] = {name: dict(getattr(report, name)) for name in ("delivered", "accepted", "refused", "failed",
                                                                   "final_states", "reached")}
    return data


def merge_batches(seed: int, concurrency: int, batches: list[dict[str, Any]], seconds: float) -> SimulationReport:
    report = SimulationReport(seed=seed, concurrency=concurrency)
    for data in batches:
        part = SimulationReport(seed=seed, concurrency=concurrency, matters=data["matters"],
                                time_passed=data["time_passed"], violations=data["violations"],
                                errors=data["errors"])
        for name, values in data["raw"].items():
            getattr(part, name).update(values)
        for kind, values in data["raw_latencies"].items():
            part.latencies[kind].extend(values)
        report.merge(part)
    report.seconds = seconds
    return report


def write(report: SimulationReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
