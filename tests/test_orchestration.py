"""ADR-001 confirmation. Test 1: whatever the order of events, no matter reaches a decision without its judge and no
transition happens outside the graph. Test 2: workers killed in the middle of a node resume from the last checkpoint,
with no side effect lost or repeated.

A run of a matter (core/runs.py) stages its case writes and commits them in one step, so only writes that outlive the
worker can differ between two kill points: the ledger, the witness, the bookings, the governance store, and the steps
of a commit itself. Every one of those points in every step of a scenario is a kill point here, with one more in the
middle of the first node. Each kill starts from a copy of the state the reference run had before that step, and after
a new worker recovers, the matter must be exactly where the reference run is after the step: the same messages once
each, the same audit trail, ledger, bookings and evidence, and one commitment per draw, which the judge comes from. A
kill before a draw's commitment may give another judge, since that randomness was never fixed or revealed; a kill after
it never can.
"""

import asyncio
import os
import shutil
from collections import Counter
from datetime import timedelta

import pytest

from governed_case_agents.core.audit import AuditLog
from governed_case_agents.core.autonomy import Governance
from governed_case_agents.core.clock import CourtClock
from governed_case_agents.core.draw import verify
from governed_case_agents.core.entropy import HashChainWitness
from governed_case_agents.core.ledger import Ledger
from governed_case_agents.core.runs import RunConflict, Runs
from governed_case_agents.core.store import CaseStore
from governed_case_agents.scenarios.eu_payment_order.models import (
    AllocationDecision,
    BookingDecision,
    GateDecision,
    OrderDecision,
    SignatureDecision,
)
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.scheduling import Bookings
from governed_case_agents.scenarios.eu_payment_order.simulation import simulate, violations
from governed_case_agents.scenarios.eu_payment_order.workflow import (
    approve_translation,
    decide,
    decide_allocation,
    decide_booking,
    expire_time_limit,
    lodge_opposition,
    record_hearing,
    record_service,
    recover,
    rectify,
    sign,
    sign_order,
    start_matter,
)

CRITICAL = ["claimant", "defendant", "principal", "interest", "opposition"]
DURABLE = {"Ledger.append", "HashChainWitness._save", "Bookings._save", "Governance._append", "Governance._rewrite",
           "Runs.commit", "AuditLog.write", "CaseStore.write"}
IN_MEMORY = "AuditLog.append"  # a staged write: killing here stands for killing anywhere inside a node


class WorkerKilled(BaseException):
    """The worker process dies: no except clause handles it and nothing after it runs."""


class Killer:
    """Counts the writes a worker makes and kills it at the chosen one."""

    POINTS = [(Ledger, "append"), (HashChainWitness, "_save"), (Bookings, "_save"), (Governance, "_append"),
              (Governance, "_rewrite"), (Runs, "commit"), (AuditLog, "write"), (CaseStore, "write"),
              (AuditLog, "append")]

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        self.at: int | None = None
        for cls, name in self.POINTS:
            monkeypatch.setattr(cls, name, self._wrap(getattr(cls, name), f"{cls.__name__}.{name}"))

    def _wrap(self, original, label):
        def wrapper(*args, **kwargs):
            self.calls.append(label)
            if self.at is not None and len(self.calls) == self.at:
                self.at = None
                raise WorkerKilled(label)
            return original(*args, **kwargs)
        return wrapper


def judge_of(rt, case_id):
    return rt.store.get(case_id).get("judge") or rt.store.get(case_id)["pending_gate"].get("judge_id")


def order_steps(filing):
    case_id = "EPO-2026-0001"

    async def expire_after_30_days(rt):
        CourtClock(rt.state_dir / "clock.json").advance(timedelta(days=31))
        return await expire_time_limit(rt, case_id)

    return case_id, [
        ("lodge", lambda rt: start_matter(rt, filing(case_id))),
        ("approve the allocation", lambda rt: decide_allocation(rt, case_id, AllocationDecision(
            decision="approve", by="president-1"))),
        ("sign the order", lambda rt: sign_order(rt, case_id, OrderDecision(
            decision="sign", by=judge_of(rt, case_id), confirmed=CRITICAL))),
        ("record service", lambda rt: record_service(rt, case_id)),
        ("let the opposition period pass", expire_after_30_days),
        ("declare it enforceable", lambda rt: sign(rt, case_id, SignatureDecision(
            decision="sign", by=judge_of(rt, case_id)))),
    ]


def rectification_steps(filing, corrected):
    case_id = "EPO-2026-0002"
    return case_id, [
        ("lodge", lambda rt: start_matter(rt, filing(case_id))),
        ("approve Form B", lambda rt: decide(rt, case_id, GateDecision(decision="approve", by="registrar-7"))),
        ("rectify", lambda rt: rectify(rt, case_id, corrected(case_id))),
    ]


def hearing_steps(filing):
    case_id = "EPO-2026-0001"
    _, order = order_steps(filing)
    return case_id, [
        *order[:4],
        ("oppose", lambda rt: lodge_opposition(rt, case_id, "The chairs were never delivered.")),
        ("approve the booking", lambda rt: decide_booking(rt, case_id, BookingDecision(
            decision="approve", by="registrar-7"))),
        ("record the hearing", lambda rt: record_hearing(rt, case_id, by=judge_of(rt, case_id))),
    ]


def fingerprint(rt, case_id):
    """Everything a kill could lose or repeat. IDs and times differ between runs, so they are left out."""
    record = rt.store.get(case_id)
    events = rt.audit.events(case_id)
    commits = rt.ledger.entries("draw.commit", subject=case_id)
    allocations = record.get("allocations", [])
    return {
        "state": record["state"],
        "waits at": (record.get("pending_gate") or {}).get("gate"),
        "outbox": [m["kind"] for m in rt.store.outbox(case_id)],
        "transitions": [(e["data"]["from_state"], e["data"]["to_state"], e["data"]["trigger"])
                        for e in events if e["type"] == "gca.transition"],
        "events": Counter(e["type"] for e in events),
        "audit intact": rt.audit.verify(case_id).ok,
        "ledger intact": rt.ledger.verify() is None,
        "draws": [c["body"]["sequence"] for c in commits],
        "reveals": len(rt.ledger.entries("draw.reveal", subject=case_id)),
        "allocations": [(a["sequence"], a["status"]) for a in allocations],
        "each judge is its committed draw's outcome": [a["judge_id"] for a in allocations] == [
            r["body"]["outcome"] for r in rt.ledger.entries("draw.reveal", subject=case_id)],
        "record holds": sorted(key for key, value in record.items() if value not in (None, [], {}, False)),
        "drafts": [(d.get("order"), d.get("status")) for d in record.get("drafts", [])],
        "proposals": [(p["tool"], p["status"]) for p in record.get("proposals", [])],
        "review tasks": [(t["reference"], t["status"]) for t in record.get("review_tasks", [])],
        "hearing": (record.get("hearing") or {}).get("slot_id"),
        "hearing rounds": [(r["round"], (r.get("resolution") or {}).get("slot_id"))
                           for r in record.get("hearing_rounds", [])],
        "drawn judge is the committed draw's": all(
            a["bundle"]["commit"]["digest"] == c["digest"] for a, c in zip(allocations, commits, strict=False)),
        "decisions in the ledger": len([e for kind in ("allocation.approved", "allocation.rejected")
                                        for e in rt.ledger.entries(kind, subject=case_id)]),
        "evidence": sorted(o["kind"] for o in rt.governance.outcomes() if o["case_id"] == case_id),
        "hearings booked": len([b for b in rt.bookings.active() if b["case_id"] == case_id]),
        "left behind": (rt.runs.markers(), rt.runs.journals()),
    }


async def reference(tmp_path, killer, case_id, steps):
    """The scenario with nothing killed: for each step, a copy of the state before it, its kill points, and the
    fingerprint after it."""
    rt = Runtime.create(tmp_path / "reference")
    rt.witness.anchor()  # published at set-up, before any matter: the chain's seed exists before the first draw
    before, points, after = [], [], []
    for index, (_, step) in enumerate(steps):
        before.append(shutil.copytree(rt.state_dir, tmp_path / f"before-{index}"))
        start = len(killer.calls)
        await step(rt)
        labels = killer.calls[start:]
        first_in_memory = labels.index(IN_MEMORY) if IN_MEMORY in labels else None
        points.append([i + 1 for i, label in enumerate(labels) if label in DURABLE or i == first_in_memory])
        after.append(fingerprint(rt, case_id))
    return before, points, after


SCENARIOS = {"order and enforceability": lambda filing, corrected: order_steps(filing),
             "rectification": rectification_steps,
             "opposition and hearing": lambda filing, corrected: hearing_steps(filing)}


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_a_killed_worker_resumes_with_no_side_effect_lost_or_repeated(tmp_path, monkeypatch, filing, corrected,
                                                                            scenario):
    killer = Killer(monkeypatch)
    case_id, steps = SCENARIOS[scenario](filing, corrected)
    before, points, after = await reference(tmp_path, killer, case_id, steps)
    assert after[-1]["left behind"] == ([], []) and after[-1]["audit intact"]
    tried = 0
    for index, (name, step) in enumerate(steps):
        for point in points[index]:
            state = shutil.copytree(before[index], tmp_path / f"killed-{index}-{point}")
            label, worker = None, Runtime.create(state)
            killer.at = len(killer.calls) + point
            try:
                await step(worker)
            except WorkerKilled as killed:
                label = str(killed)
            assert label is not None, f"{name}: nothing was killed at point {point}"
            restarted = Runtime.create(state)
            await recover(restarted)
            if index == 0 and not restarted.store.exists(case_id):
                await step(restarted)  # killed before anything of the lodging was kept: the portal lodges again
            assert fingerprint(restarted, case_id) == after[index], f"killed during '{name}' at {label}"
            tried += 1
    assert tried >= 2 * len(steps)


async def test_a_run_commits_as_a_unit_or_leaves_the_matter_where_it_waited(tmp_path, monkeypatch, filing):
    killer = Killer(monkeypatch)
    rt = Runtime.create(tmp_path / "state")
    await start_matter(rt, filing("EPO-2026-0002"))
    before = (rt.store.get("EPO-2026-0002"), rt.audit.events("EPO-2026-0002"), rt.store.outbox("EPO-2026-0002"))
    killer.at = len(killer.calls) + 1  # the run's first write
    with pytest.raises(WorkerKilled):
        await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    restarted = Runtime.create(tmp_path / "state")
    assert (restarted.store.get("EPO-2026-0002"), restarted.audit.events("EPO-2026-0002"),
            restarted.store.outbox("EPO-2026-0002")) == before, "nothing of the killed run is visible"
    (marker,) = restarted.runs.markers()
    assert marker["kind"] == "resume" and marker["payload"]["gate"] == "form_b_approval"

    notes = await recover(restarted)
    assert "delivered the resume again" in notes[0]
    record = restarted.store.get("EPO-2026-0002")
    assert record["state"] == "AwaitingRectification" and record["last_run"] == marker["run_id"]
    assert [m["kind"] for m in restarted.store.outbox("EPO-2026-0002")] == ["form_b_notice"]
    assert restarted.runs.markers() == [] and restarted.audit.verify("EPO-2026-0002").ok


async def test_a_translation_a_dead_worker_was_approving_is_sent_once_after_recovery(tmp_path, monkeypatch, filing):
    killer = Killer(monkeypatch)
    rt = Runtime.create(tmp_path / "state")
    await start_matter(rt, filing("EPO-2026-0002"))
    await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    task = next(t for t in rt.store.get("EPO-2026-0002")["translation_tasks"] if t["tier"] == 2)
    killer.at = len(killer.calls) + 1
    with pytest.raises(WorkerKilled):
        await approve_translation(rt, "EPO-2026-0002", task["task_id"], text="Aufforderung (Formblatt B).",
                                  by="translator-4", role="certified_translator")
    restarted = Runtime.create(tmp_path / "state")
    assert "delivered the translation again" in (await recover(restarted))[0]
    assert [m["kind"] for m in restarted.store.outbox("EPO-2026-0002")] == ["form_b_notice", "translation"]
    approved = next(t for t in restarted.store.get("EPO-2026-0002")["translation_tasks"] if t["tier"] == 2)
    assert approved["status"] == "approved" and restarted.runs.markers() == []


async def test_a_draw_a_dead_worker_committed_is_completed_never_drawn_again(tmp_path, monkeypatch, filing):
    killer = Killer(monkeypatch)
    rt = Runtime.create(tmp_path / "state")
    start = len(killer.calls)
    await start_matter(rt, filing("EPO-2026-0001"))
    labels = killer.calls[start:]
    commit_point = [i for i, label in enumerate(labels) if label == "Ledger.append"][-1] + 1  # the reveal
    rt = Runtime.create(tmp_path / "killed")
    killer.at = len(killer.calls) + commit_point + 1  # just after the outcome is in the ledger
    with pytest.raises(WorkerKilled):
        await start_matter(rt, filing("EPO-2026-0001"))
    (outcome,) = [e["body"]["outcome"] for e in rt.ledger.entries("draw.reveal", subject="EPO-2026-0001")]

    restarted = Runtime.create(tmp_path / "killed")
    await recover(restarted)
    record = restarted.store.get("EPO-2026-0001")
    assert record["state"] == "AllocationProposed" and record["allocations"][0]["judge_id"] == outcome
    assert len(restarted.ledger.entries("draw.commit", subject="EPO-2026-0001")) == 1, "no second draw"
    assert all(check.ok is not False for check in verify(record["allocations"][0]["bundle"], restarted.ledger,
                                                          restarted.entropy_sources))


async def test_a_run_that_fails_leaves_nothing_and_nothing_to_recover(make_runtime, monkeypatch, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    before = (rt.store.get("EPO-2026-0002"), rt.audit.events("EPO-2026-0002"), rt.governance.outcomes())

    def unavailable(self, *args, **kwargs):
        raise OSError("the outbox is unavailable")

    monkeypatch.setattr(CaseStore, "send", unavailable)
    with pytest.raises(Exception, match="unavailable"):
        await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    assert (rt.store.get("EPO-2026-0002"), rt.audit.events("EPO-2026-0002"), rt.governance.outcomes()) == before
    assert rt.runs.markers() == [] and await recover(make_runtime()) == []


async def test_a_later_decision_overtakes_one_a_dead_worker_never_applied(tmp_path, monkeypatch, filing):
    killer = Killer(monkeypatch)
    rt = Runtime.create(tmp_path / "state")
    await start_matter(rt, filing("EPO-2026-0002"))
    killer.at = len(killer.calls) + 1
    with pytest.raises(WorkerKilled):
        await decide(rt, "EPO-2026-0002", GateDecision(decision="reject", by="registrar-7"))
    other = Runtime.create(tmp_path / "state")  # another worker takes the registrar's later decision
    await decide(other, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    assert await recover(Runtime.create(tmp_path / "state")) == [], "the later run replaced the dead run's marker"
    record = other.store.get("EPO-2026-0002")
    decided = [e["data"]["decision"] for e in other.audit.events("EPO-2026-0002") if e["type"] == "gca.gate.decided"]
    assert record["state"] == "AwaitingRectification" and decided == ["approve"], "the unanswered rejection is gone"


async def test_two_workers_cannot_both_apply_a_decision(tmp_path, filing):
    first, second = Runtime.create(tmp_path / "state"), Runtime.create(tmp_path / "state")
    await start_matter(first, filing("EPO-2026-0002"))
    approve = GateDecision(decision="approve", by="registrar-7")
    results = await asyncio.gather(decide(first, "EPO-2026-0002", approve), decide(second, "EPO-2026-0002", approve),
                                   return_exceptions=True)
    refused = [r for r in results if isinstance(r, Exception)]
    assert len(refused) == 1 and isinstance(refused[0], RunConflict | ValueError)
    assert [m["kind"] for m in first.store.outbox("EPO-2026-0002")] == ["form_b_notice"]
    assert first.audit.verify("EPO-2026-0002").ok and first.runs.markers() == []


async def test_no_matter_reaches_a_decision_without_its_judge_whatever_the_order_of_events(tmp_path):
    """Test 1 on a few matters; `gca simulate --matters 10000` runs it in full (evals/results)."""
    report = await simulate(tmp_path / "court", matters=int(os.environ.get("GCA_SIMULATED_MATTERS", "12")), seed=7,
                            concurrency=4)
    assert report.violations == [] and report.errors == [], report.summary()
    assert report.reached["Issued"] and sum(report.refused.values()), "the walk reached a decision and was refused"


async def test_the_invariants_catch_a_decision_without_its_judge(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0001"))
    await decide_allocation(rt, "EPO-2026-0001", AllocationDecision(decision="approve", by="president-1"))
    assert violations(rt, "EPO-2026-0001") == []

    rt.store.send("EPO-2026-0001", "form_e_order", {"to": "defendant"}, idempotency_key="planted")
    assert "form_e_order was sent, but the matter was never Issued" in violations(rt, "EPO-2026-0001")
    rt.store.update("EPO-2026-0001", state="Issued")
    assert any("last audited transition ended in OrderDrafted" in v for v in violations(rt, "EPO-2026-0001"))
    agent = {"kind": "agent", "id": "drafting", "role": "agent"}
    rt.audit.append("EPO-2026-0001", "transition", actor=agent, summary="planted", from_state="OrderDrafted",
                    to_state="Issued", trigger="judge_signs_form_e")
    found = violations(rt, "EPO-2026-0001")
    assert "OrderDrafted -> Issued by agent is not in the graph" in found
    assert "Issued was reached by agent (agent), not a judge" in found
    judge = {"kind": "human", "id": rt.store.get("EPO-2026-0001")["judge"], "role": "judge"}
    rt.audit.append("EPO-2026-0001", "transition", actor=judge, summary="planted", from_state="Issued",
                    to_state="Served", trigger="service_confirmed")
    assert "Issued -> Served by human is not in the graph" in violations(rt, "EPO-2026-0001")
