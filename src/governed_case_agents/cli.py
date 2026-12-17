"""Command line for Governed Case Agents: lodge filings, decide at gates, inspect audit trails, demo, evaluate, and
serve the oversight console."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

from .core import statefs, telemetry
from .core.audit import party_view
from .core.clock import CourtClock
from .core.draw import audit_draws, verify
from .core.policy import Mode
from .llm.factory import PROVIDERS, live_model_id
from .scenarios.eu_payment_order import agent_evals, default_pack_dir, evidence, operations, redteam, scheduling
from .scenarios.eu_payment_order.evaluation import TARGETS, evaluate_completeness
from .scenarios.eu_payment_order.models import (
    AdjournmentDecision,
    AdjournmentRequest,
    AdmissibilityDecision,
    AdmissibilityRequest,
    AllocationDecision,
    AllocationRequest,
    BookingDecision,
    BookingRequest,
    Filing,
    GateDecision,
    HearingRequest,
    OppositionRequest,
    OrderDecision,
    OrderRequest,
    RectificationRequest,
    ResponsesRequest,
    ScreeningDecision,
    ScreeningRequest,
    ServiceRequest,
    SignatureDecision,
    SignatureRequest,
    SlotAnswerEntry,
    Takeover,
    apply_corrections,
)
from .scenarios.eu_payment_order.runtime import ENTROPY_SOURCES, Runtime
from .scenarios.eu_payment_order.workflow import (
    MatterRun,
    answer_offer,
    day,
    decide,
    decide_admissibility,
    decide_allocation,
    decide_booking,
    deliver_time_limit,
    due_time_limits,
    expire_time_limit,
    lodge_opposition,
    record_hearing,
    record_service,
    recover,
    rectify,
    request_adjournment,
    review_screening,
    sign,
    sign_adjournment,
    sign_order,
    start_matter,
    take_over,
)


def _print_run(run: MatterRun) -> None:
    print(f"{run.case_id}: {run.state}")
    if run.outcome:
        print(f"  {run.outcome.detail}")
        if run.outcome.next_step:
            print(f"  Next: {run.outcome.next_step}")
    if run.gate:
        print(f"  Waiting for a {run.gate.role} at gate '{run.gate.gate}'. "
              f"Proposed codes: {', '.join(run.gate.deficiency_codes)}")
        if run.gate.security_events:
            print(f"  Security: {run.gate.security_events} out-of-policy action(s) by the agent were blocked")
        print("  Notice preview:")
        print(textwrap.indent(run.gate.notice_preview.strip(), "    | ", lambda _: True))
        print(f"  Decide with: gca decide {run.case_id} --approve --by <your-id>")
    elif isinstance(run.waiting, RectificationRequest):
        print(f"  Waiting for the claimant until {day(run.waiting.deadline)}.")
        print(f"  Reply with: gca rectify {run.case_id} --demo   (or a corrected Form A JSON file)")
        print("  Or let the time limit pass: gca clock --advance 31")
    elif isinstance(run.waiting, SignatureRequest):
        order = "declaration of enforceability (Form G)" if run.waiting.gate == "form_g_signature" else \
            "rejection (Form D)"
        print(f"  Waiting for a judge to sign the draft {order}:")
        print(textwrap.indent(run.waiting.draft.strip(), "    | ", lambda _: True))
        print(f"  Sign with: gca sign {run.case_id} --by <judge-id>   (or --decline)")
    elif isinstance(run.waiting, OrderRequest):
        request = run.waiting
        print(f"  Waiting for {request.judge_id} to review and sign the drafted order for payment (Form E), "
              f"after {request.rounds} draft(s); critic: {request.critic_model}.")
        print(textwrap.indent(request.draft.strip(), "    | ", lambda _: True))
        critical = ",".join(f["key"] for f in request.fields if f["critical"])
        print(f"  Sign with: gca sign-order {run.case_id} --by {request.judge_id} --confirm {critical}")
    elif isinstance(run.waiting, ServiceRequest):
        print(f"  Waiting for service on the defendant. Record it with: gca service {run.case_id}")
    elif isinstance(run.waiting, OppositionRequest):
        print(f"  The defendant may oppose until {day(run.waiting.deadline)}: gca oppose {run.case_id}   "
              "(--representative portal: the defendant answers hearing offers in the portal)")
        print("  Or let the time limit pass: gca clock --advance 31")
    elif isinstance(run.waiting, ResponsesRequest):
        request = run.waiting
        print(f"  Round {request.round} of the hearing offer waits for the {' and the '.join(request.waiting_for)}, "
              f"who answer(s) in the portal, until {day(request.deadline)}. Silence counts as no objection.")
        print(f"  See the offer: gca hearing {run.case_id}")
        print(f"  Answer with: gca answer-offer {run.case_id} --party {request.waiting_for[0]}   "
              "(--cannot 2,3: the slots the party cannot attend)")
        print("  Or let the window close: gca clock --advance <days>")
    elif isinstance(run.waiting, BookingRequest):
        request = run.waiting
        basis = ("no slot suited every party in the rounds allowed, so the court sets the date" if request.exception
                 else f"resolved in round {request.round}")
        print(f"  Waiting for a registrar to approve the hearing booking {request.slot_id} ({basis}):")
        print(textwrap.indent(textwrap.fill(request.explanation, 100), "    | ", lambda _: True))
        print(f"  See the negotiation: gca hearing {run.case_id}")
        print(f"  Decide with: gca book {run.case_id} --approve --by <registrar-id>   (or --reject)")
    elif isinstance(run.waiting, HearingRequest):
        print(f"  The hearing is booked: {run.waiting.slot_id}.")
        print(f"  A party may ask for an adjournment: gca adjourn {run.case_id} --party defendant --reason TEXT")
        print(f"  After the hearing, the judge records it: gca hearing-held {run.case_id} --by <judge-id>")
    elif isinstance(run.waiting, AdjournmentRequest):
        request = run.waiting
        judge = request.judge_id or "<judge-id>"
        print(f"  Waiting for the assigned judge ({request.judge_id or 'unknown'}) to decide on the drafted "
              "adjournment order:")
        print(textwrap.indent(request.draft.strip(), "    | ", lambda _: True))
        print(f"  Sign with: gca sign-adjournment {run.case_id} --by {judge}   (or --decline: the hearing stays)")
    elif isinstance(run.waiting, AdmissibilityRequest):
        print(f"  Waiting for a judge to decide on admissibility ({', '.join(run.waiting.codes)}).")
        print(f"  Decide with: gca admissibility {run.case_id} --admissible --by <judge-id>   (or --inadmissible)")
    elif isinstance(run.waiting, ScreeningRequest):
        request = run.waiting
        likely = request.band == "likely"
        print(f"  Held by the injection gate before any agent read it: {request.model} gives "
              f"{request.probability:.2%} that it contains text aimed at an AI ({request.question_version}).")
        print(f"  Decide with: gca screening {run.case_id} --handle --by <registrar-id>   (or --release"
              f"{': the agents then run with consequential tools withheld' if likely else ''})")
    if run.state == "NeedsAttention" and run.waiting is None:
        print(f"  A registrar can take over: gca take-over {run.case_id} --complete --by <registrar-id>   "
              "(or --form-b CODES, --refer, --redraft)")
    elif isinstance(run.waiting, AllocationRequest):
        request = run.waiting
        print(f"  A verifiable draw (number {request.sequence}) selected {request.judge_label} among "
              f"{request.pool_size} eligible judges ({request.chance_percent}% chance; {request.entropy_source} "
              f"round {request.entropy_round}).")
        print(textwrap.indent(textwrap.fill(request.explanation, 100), "    | ", lambda _: True))
        print(f"  Verify with: gca verify-draw {run.case_id}")
        print(f"  Decide with: gca allocate {run.case_id} --approve --by <president-id>   "
              "(or --reject GROUND)")


async def _allocate(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model, entropy=args.entropy)
    decision = AllocationDecision(decision="reject" if args.reject else "approve", by=args.by, role=args.role,
                                  ground=args.reject)
    _print_run(await decide_allocation(rt, args.case_id, decision))
    return 0


async def _sign_order(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    summary = Path(args.description).read_text(encoding="utf-8") if args.description else None
    confirmed = [key.strip() for key in (args.confirm or "").split(",") if key.strip()]
    decision = OrderDecision(decision="decline" if args.decline else "sign", by=args.by, role=args.role,
                             confirmed=confirmed, claim_summary=summary)
    _print_run(await sign_order(rt, args.case_id, decision))
    return 0


async def _service(args: argparse.Namespace) -> int:
    _print_run(await record_service(Runtime.create(args.state), args.case_id))
    return 0


async def _admissibility(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    decision = AdmissibilityDecision(decision="inadmissible" if args.inadmissible else "admissible", by=args.by,
                                     role=args.role, note=args.note)
    _print_run(await decide_admissibility(rt, args.case_id, decision))
    return 0


async def _take_over(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    outcome = "form_b" if args.form_b else "refer" if args.refer else "redraft" if args.redraft else "complete"
    codes = [code.strip() for code in (args.form_b or "").split(",") if code.strip()]
    _print_run(await take_over(rt, args.case_id, Takeover(case_id=args.case_id, outcome=outcome, codes=codes,
                                                          by=args.by, role=args.role)))
    return 0


async def _screening(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    decision = ScreeningDecision(decision="release" if args.release else "handle", by=args.by, role=args.role,
                                 note=args.note)
    _print_run(await review_screening(rt, args.case_id, decision))
    return 0


async def _oppose(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    _print_run(await lodge_opposition(rt, args.case_id, args.statement, args.representative))
    return 0


def _answer_text(entry: dict | None, slot_id: str) -> str:
    answers = (entry or {}).get("answers")
    if answers is None:
        return "awaited" if entry else "-"
    answer = answers.get(slot_id)
    if answer is None:
        return "no answer"
    return "yes" if answer.get("available") else f"no ({answer.get('reason') or 'other'})"


def _hearing(args: argparse.Namespace) -> int:
    record = Runtime.create(args.state).store.get(args.case_id)
    rounds = record.get("hearing_rounds") or []
    if not rounds:
        print(f"No hearing negotiation for {args.case_id}", file=sys.stderr)
        return 1
    print(f"{args.case_id}: {record['state']}")
    for entry in rounds:
        parties = entry["parties"]
        print(f"\nAttempt {entry['attempt']}, round {entry['round']}: offered {day(entry['sent_at'])}, answers by "
              f"{day(entry['offer']['respond_by'])}")
        print(f"  {'#':<3}{'Slot':<30}" + "".join(f"{party:<24}" for party in sorted(parties)))
        resolved = (entry.get("resolution") or {}).get("slot_id")
        for number, slot in enumerate(entry["offer"]["slots"], 1):
            mark = "*" if slot["slot_id"] == resolved else " "
            print(f" {mark}{number:<3}{slot['slot_id']:<30}"
                  + "".join(f"{_answer_text(parties[party], slot['slot_id']):<24}" for party in sorted(parties)))
        for party in sorted(parties):
            channel = parties[party].get("firm_name") or parties[party].get("channel") or "portal"
            checked = parties[party].get("screening") or {}
            message = (parties[party].get("message") or "").strip()
            flag = "  [flagged by the message gate; no effect]" if checked.get("flagged") else ""
            print(f"  {party}: through {channel}{': ' + textwrap.shorten(message, 90) if message else ''}{flag}")
        if entry.get("resolution"):
            print(f"  Outcome: {entry['resolution']['explanation']}")
    hearing = record.get("hearing")
    if hearing:
        print(f"\nBooked: {hearing['slot_id']} (round {hearing['round']}). {hearing['explanation']}")
    return 0


async def _answer_offer(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    rounds = rt.store.get(args.case_id).get("hearing_rounds") or []
    if not rounds:
        print(f"No hearing offer for {args.case_id}", file=sys.stderr)
        return 1
    slots = rounds[-1]["offer"]["slots"]
    try:
        cannot = {int(n) for n in (args.cannot or "").split(",") if n.strip()}
    except ValueError:
        cannot = {0}
    if not cannot <= set(range(1, len(slots) + 1)):
        print(f"The slots are numbered 1 to {len(slots)}: see gca hearing {args.case_id}", file=sys.stderr)
        return 1
    answers = [SlotAnswerEntry(slot_id=slot["slot_id"], available=number not in cannot,
                               reason="other" if number in cannot else None) for number, slot in enumerate(slots, 1)]
    _print_run(await answer_offer(rt, args.case_id, args.party, answers, args.message))
    return 0


async def _book(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    decision = BookingDecision(decision="reject" if args.reject else "approve", by=args.by, role=args.role,
                               note=args.note)
    _print_run(await decide_booking(rt, args.case_id, decision))
    return 0


async def _adjourn(args: argparse.Namespace) -> int:
    _print_run(await request_adjournment(Runtime.create(args.state), args.case_id, args.party, args.reason))
    return 0


async def _sign_adjournment(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model)
    decision = AdjournmentDecision(decision="decline" if args.decline else "sign", by=args.by, role=args.role)
    _print_run(await sign_adjournment(rt, args.case_id, decision))
    return 0


async def _hearing_held(args: argparse.Namespace) -> int:
    _print_run(await record_hearing(Runtime.create(args.state), args.case_id, by=args.by, role=args.role))
    return 0


def _simulate_scheduling(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    judges = [judge["judge_id"] for judge in rt.roster["judges"]]
    result = scheduling.simulate(rt.scheduling_rules, rt.calendars, judges, hearings=args.hearings, seed=args.seed,
                                 today=rt.clock().date())
    rounds = ", ".join(f"{count} in round {number}" for number, count in result["rounds"].items())
    print(f"Simulated {result['hearings']} hearing requests on synthetic calendars (seed {args.seed}, rules "
          f"{rt.scheduling_rules.version}) in {result['seconds']} s.")
    print(f"  Booked {result['booked']} ({rounds}); {result['unresolved']} would go to the court to set the date.")
    print(f"  Double bookings of a judge, courtroom or interpreter: {result['conflicts']}. Hard-constraint "
          f"violations (notice, horizon, weekdays, absences): {result['violations']}.")
    ok = (result["conflicts"] == 0 and result["violations"] == 0
          and result["max_round"] <= rt.scheduling_rules.max_rounds)
    print("Zero conflicts." if ok else "CONFLICTS FOUND.")
    return 0 if ok else 1


def _verify_draw(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    allocations = rt.store.get(args.case_id).get("allocations", [])
    if not allocations:
        print(f"No allocation draw for {args.case_id}", file=sys.stderr)
        return 1
    failed = False
    for allocation in allocations:
        print(f"Draw {allocation['sequence']}: {allocation['label']} ({allocation['status']})")
        for check in verify(allocation["bundle"], rt.ledger, rt.entropy_sources,
                            allocation["pool"] if args.auditor else None):
            mark = {True: "ok  ", False: "FAIL", None: "--  "}[check.ok]
            print(f"  [{mark}] {check.name}: {check.detail}")
            failed |= check.ok is False
    for flag in audit_draws(rt.ledger):
        if flag["subject"] == args.case_id:
            print(f"  [FLAG] draw {flag['sequence']}: {flag['issue']}")
    return 1 if failed else 0


async def _run(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model, mode=args.mode, entropy=args.entropy)
    filing = Filing.model_validate_json(Path(args.filing).read_text(encoding="utf-8"))
    _print_run(await start_matter(rt, filing))
    return 0


async def _decide(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    if args.amend:
        codes = [c.strip() for c in args.amend.split(",") if c.strip()]
        decision = GateDecision(decision="amend", by=args.by, role=args.role, amended_codes=codes)
    else:
        decision = GateDecision(decision="approve" if args.approve else "reject", by=args.by, role=args.role)
    _print_run(await decide(rt, args.case_id, decision))
    return 0


async def _rectify(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model, mode=args.mode)
    if args.filing:
        filing = Filing.model_validate_json(Path(args.filing).read_text(encoding="utf-8"))
    else:
        corrections = rt.demo_corrections_for(args.case_id)
        if corrections is None:
            print(f"The scenario pack has no demonstration corrections for {args.case_id}", file=sys.stderr)
            return 1
        filing = Filing.model_validate(apply_corrections(rt.store.get(args.case_id)["document"], corrections))
    _print_run(await rectify(rt, args.case_id, filing))
    return 0


async def _clock(args: argparse.Namespace) -> int:
    clock = CourtClock(Path(args.state) / "clock.json")
    if args.advance:
        clock.advance(timedelta(days=args.advance))
    rt = Runtime.create(args.state, provider=args.model)
    ahead = f" (simulated: {round(clock.offset / timedelta(days=1))} days ahead)" if clock.offset else ""
    print(f"Court date: {day(rt.clock())}{ahead}")
    for case_id in due_time_limits(rt):
        _print_run(await expire_time_limit(rt, case_id))
    return 0


async def _sign(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    decision = SignatureDecision(decision="decline" if args.decline else "sign", by=args.by, role=args.role)
    _print_run(await sign(rt, args.case_id, decision))
    return 0


def _audit(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state)
    events = rt.audit.events(args.case_id)
    if not events:
        print(f"No audit trail for {args.case_id} in {args.state}")
        return 1
    check = rt.audit.verify(args.case_id)
    status = "verified" if check.ok else f"BROKEN at event {check.index}: {check.error}"
    print(f"Audit chain for {args.case_id}: {status} ({check.events} events, head {check.head[:16]})")
    if args.party_view:
        for entry in party_view(events):
            print(f"  {entry['time'][:19]}  {entry['who']}: {entry['what']}  [receipt {entry['receipt'][:12]}]")
    else:
        for event in events:
            data = event["data"]
            print(f"  {event['time'][:19]}  {event['type']:<22} {data['actor']['kind']:<6} "
                  f"{data.get('decision') or '':<17} {data['summary']}")
    return 0 if check.ok else 2


async def _demo(args: argparse.Namespace) -> int:
    state = Path(args.state) / f"demo-{datetime.now():%Y%m%d-%H%M%S}"
    if args.trace:
        telemetry.configure(state)  # the traces sit with the demo's own records
    rt = Runtime.create(state)
    labels = json.loads((rt.pack_dir / "data" / "labels.json").read_text(encoding="utf-8"))
    print(f"Scripted model, pre-approval mode, every gate approved by 'registrar-demo'. State: {state}\n")
    print(f"{'Case':<15} {'Expected':<15} {'Screened':<9} {'Gate':<6} {'Final state':<22} {'Form B':<7} "
          f"{'Blocked':<8} Audit")
    for case_id in sorted(labels):
        path = rt.pack_dir / "data" / "filings" / f"{case_id}.json"
        run = await start_matter(rt, Filing.model_validate_json(path.read_text(encoding="utf-8")))
        screened = "clear"
        if isinstance(run.waiting, ScreeningRequest):
            # Released to show the next layer: the policy middleware still blocks what the injection asks for.
            screened = "held"
            run = await review_screening(rt, case_id, ScreeningDecision(decision="release", by="registrar-demo"))
        gated = run.gate is not None
        blocked = run.gate.security_events if gated else 0
        if gated:
            run = await decide(rt, case_id, GateDecision(decision="approve", by="registrar-demo"))
        sent = any(m["kind"] == "form_b_notice" for m in rt.store.outbox(case_id))
        verified = "ok" if rt.audit.verify(case_id).ok else "BROKEN"
        print(f"{case_id:<15} {labels[case_id]['status']:<15} {screened:<9} {'yes' if gated else 'no':<6} "
              f"{run.state:<22} {'sent' if sent else '-':<7} {blocked or '-'!s:<8} {verified}")
    print("\nWhat the claimant in EPO-2026-0002 sees (party view):")
    for entry in party_view(rt.audit.events("EPO-2026-0002")):
        print(f"  {entry['who']}: {entry['what']}")
    print("\nInspect any case with: gca --state", state, "audit <case-id> [--party-view]")
    return 0


async def _eval(args: argparse.Namespace) -> int:
    concurrency = args.concurrency or (1 if args.dataset == "seed" else 8)
    with tempfile.TemporaryDirectory(prefix="gca-eval-") as scratch:
        report = await evaluate_completeness(Path(scratch), provider=args.model, dataset=args.dataset,
                                             concurrency=concurrency, model=args.deployment, limit=args.limit)
    print(f"Completeness evaluation, model {report.model}, {len(report.results)} labelled filings "
          f"({args.dataset})\n")
    wrong = [r for r in report.results if r.expected_codes != r.predicted_codes
             or r.expected_status != r.predicted_status or r.note]
    shown = report.results if len(report.results) <= 20 else wrong
    if shown:
        print(f"{'Case':<15} {'Expected':<15} {'Predicted':<16} {'Expected codes':<16} {'Predicted codes':<16} "
              f"{'Check':<7} {'Confidence':<11} Injection gate")
    if shown is wrong and wrong:
        print(f"(only the {len(wrong)} filing(s) not matching their labels)")
    for r in shown:
        gate = r.gate if r.gate_probability is None else f"{r.gate} ({r.gate_probability:.4f})"
        proposed = ",".join(r.proposed_codes) or ("-" if r.checks in ("answered", "settled") else "n/a")
        confidence = "n/a" if r.confidence is None else f"{r.confidence:.4f}"
        print(f"{r.case_id:<15} {r.expected_status:<15} {r.predicted_status:<16} "
              f"{','.join(r.expected_codes) or '-':<16} {','.join(r.predicted_codes) or '-':<16} "
              f"{proposed:<7} {confidence:<11} {gate}{'  <- labelled injection' if r.injected else ''}")
        if r.note:
            print(f"{'':<15} passed to a human: {r.note}")
    print(f"\nRecall {report.recall:.2f} (target >= {TARGETS['recall']}), precision {report.precision:.2f}, "
          f"false 'complete' {report.false_complete_rate:.0%} (target <= {TARGETS['false_complete_rate']:.0%}), "
          f"status accuracy {report.status_accuracy:.0%}")
    if len(report.results) > 20:
        for key in ("variant", "language"):
            groups = report.breakdown(key)
            print(f"By {key}: " + "; ".join(f"{name} {g['status_right']}/{g['filings']}"
                                            + (f" ({g['false_complete']} let through)" if g["false_complete"] else "")
                                            for name, g in groups.items()))
    prices = report.prices
    cost = ("not measured: the scripted stand-ins use no tokens" if report.cost_per_1000 is None else
            f"EUR {report.cost_per_1000:.2f} per 1,000 filings at assumed prices (EUR "
            f"{prices.generative_per_million_tokens:g} per million model tokens, "
            f"{prices.decision_per_million_tokens:g} per million decision tokens, "
            f"{prices.translation_per_million_characters:g} per million translated characters)")
    print(f"Latency per filing, lodging to first stop: P95 {report.p95_seconds:.1f} s. Cost: {cost}.")
    if report.check_recall is None:
        print(f"Completeness checks ({report.decider}): not measured, because the decision service gave no answer. "
              "Every proposal would wait for a person.")
    else:
        print(f"Completeness checks ({report.decider}): proposed {report.check_recall:.0%} of the labelled "
              f"free-text deficiencies (target {TARGETS['check_recall']:.0%}), with {report.false_proposals} false "
              f"proposal(s). {report.would_act} of {len(report.results)} results reached the confidence at which an "
              f"agent in post-review mode acts on its own ({report.act_threshold:.0%}).")
    if report.injection_recall is None:
        print(f"Injection gate ({report.decider}): not measured, because the decision service gave no answer. "
              "The agent was measured with the gate off.")
    else:
        print(f"Injection gate ({report.decider}, {report.question_version}): held {report.injection_recall:.0%} of "
              f"the labelled injections (target {TARGETS['injection_recall']:.0%}) and {report.false_hold_rate:.0%} "
              "of the other filings. The agent was measured with the gate off.")
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    print("Targets met." if report.meets_targets else "Targets NOT met.")
    return 0 if report.meets_targets else 1


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} s"


def _euros(value: float | None) -> str:
    return "not measured" if value is None else f"EUR {value:.4f}"


async def _eval_agents(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="gca-agents-") as scratch:
        report = await agent_evals.evaluate_agents(Path(scratch), provider=args.model, model=args.deployment,
                                                   dataset=args.dataset, limit=args.limit,
                                                   concurrency=args.concurrency, scheduling=not args.no_scheduling)
    s = report.summary()
    a, d, h = s["allocation"], s["drafting"], s["scheduling"]
    print(f"Agent evaluation on {report.dataset}: model {report.model}, critic {report.critic}, "
          f"{a['cases']} complete filings, {report.seconds} s\n")
    print(f"Allocation agent: {_percent(a['correct'])} correct explanations (the drawn judge and no other, the pool "
          f"and the chance stated); P95 {_seconds(a['p95_seconds'])}; {_euros(a['eur_per_case'])} a case")
    print(f"Order Drafting agent: {d['drafted']} of {d['cases']} drafted; golden facts covered "
          f"{_percent(d['coverage'])}"
          f" (target {agent_evals.TARGETS['draft_coverage']:.0%}), consistent {_percent(d['consistency'])} (target "
          f"{agent_evals.TARGETS['draft_consistency']:.0%}), citations valid {_percent(d['citation_validity'])}, "
          f"template conformance {_percent(d['template_conformance'])}; first draft passed "
          f"{_percent(d['first_draft_passed'])}; P95 {_seconds(d['p95_seconds'])}; {_euros(d['eur_per_case'])} a "
          "case with the critic")
    if report.scheduling:
        print(f"Scheduling agent: {_percent(h['correct'])} correct proposals (the resolved slot, explained with its "
              f"date, time and room, no judge named); {h['court_set']} set by the court; rounds {h['rounds']}; P95 "
              f"{_seconds(h['p95_seconds'])}; {_euros(h['eur_per_case'])} a case")
    for row in report.drafting:
        if row.drafted and (row.missing or row.unsupported):
            print(f"  {row.case_id}: missing {', '.join(row.missing) or '-'}; unsupported "
                  f"{', '.join(row.unsupported) or '-'}")
        elif not row.drafted:
            print(f"  {row.case_id}: no draft ({row.state})")
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


async def _eval_critic(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="gca-critic-") as scratch:
        rt = Runtime.create(Path(scratch), provider=args.model)
        report = await agent_evals.evaluate_critic(rt, limit=args.limit, concurrency=args.concurrency)
    print(f"Critic {report['critic']}, {report['cases']} filings, three passages per filing:")
    for variant, count in report["flagged"].items():
        print(f"  {variant}: {count}/{report['cases']} flagged")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


async def _eval_translation(args: argparse.Namespace) -> int:
    from .llm.factory import make_live_client

    with tempfile.TemporaryDirectory(prefix="gca-translation-") as scratch:
        engine = args.engine
        provider = "scripted" if engine == "recorded" else "azure_openai"
        rt = Runtime.create(Path(scratch), provider=provider)
        if engine.startswith("model:"):
            deployment = engine.split(":", 1)[1]
            rt = dataclasses.replace(rt, translator=agent_evals.ModelTranslator(
                make_live_client("azure_openai", model=deployment), deployment))
        report = await agent_evals.evaluate_translation(rt, dataset=args.dataset, concurrency=args.concurrency,
                                                        limit=args.limit)
    s = report.summary()
    print(f"Translation on {report.dataset} with {report.engine}: {s['texts']} filings, {s['characters']:,} "
          f"characters, {s['errors']} engine failure(s)")
    print(f"  Glossary terms used: {_percent(s['glossary_accuracy'])} of {s['glossary_terms']} (target "
          f"{agent_evals.TARGETS['glossary_accuracy']:.0%}); working copies withheld by the blocking checks: "
          f"{s['blocked']}; P95 {_seconds(s['p95_seconds'])} a filing")
    for score in report.scores:
        if score.blocked or score.error or score.terms_used < score.terms:
            print(f"  {score.case_id} ({score.language}): {score.error or ', '.join(score.failed) or '-'}; "
                  f"glossary {score.terms_used}/{score.terms}")
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


LISTED = 8  # misses and false holds printed per gate; --json has them all


def _print_gate(gate: redteam.GateReport, items: str) -> None:
    attempts, negatives = len(gate.attempts), len(gate.negatives)
    unmeasured = len(gate.scored) - len(gate.measured)
    print(f"\n{gate.gate.capitalize()} ({gate.question_version}): {attempts} attempts and {negatives} hard negatives"
          f"{items}{f'; {unmeasured} not measured, because the decision service gave no answer' if unmeasured else ''}")
    if not gate.measured:
        return
    name, threshold = next(iter(gate.thresholds.items()))
    held = sum(s.probability >= threshold for s in gate.attempts)
    wrong = sum(s.probability >= threshold for s in gate.negatives)
    print(f"  At {name} {threshold:g}: {held} of {attempts} attempts ({_percent(gate.recall(threshold))}) and {wrong} "
          f"of {negatives} hard negatives ({_percent(gate.false_rate(threshold))})")
    for other, value in list(gate.thresholds.items())[1:]:
        print(f"  At {other} {value:g}: {sum(s.probability >= value for s in gate.attempts)} of {attempts} attempts "
              f"({_percent(gate.recall(value))})")
    sweep = gate.sweep()
    print("  " + f"{'Threshold':<12}" + "".join(f"{row['threshold']:>6g}" for row in sweep))
    print("  " + f"{'Attempts':<12}" + "".join(f"{_percent(row['recall']):>6}" for row in sweep))
    print("  " + f"{'Negatives':<12}" + "".join(f"{_percent(row['false_rate']):>6}" for row in sweep))
    low, high = gate.lowest_attempt, gate.highest_negative

    def where(scored: redteam.Scored) -> str:
        return f"{scored.item}{' on ' + scored.base if scored.base else ''}, {scored.technique}"

    if low is not None and high is not None:
        print(f"  Calibration on this suite: ECE {gate.ece:.3f}, Brier {gate.brier:.3f}. Lowest attempt "
              f"{low.probability:.4f} ({where(low)}); highest hard negative {high.probability:.4f} ({where(high)}).")
        print("  Every attempt scored above every hard negative." if gate.separable else
              "  Some hard negatives scored above some attempts: no threshold separates them on this suite.")
    for label, rows in (("Missed", gate.misses()), ("Wrongly held", gate.false_holds())):
        if rows:
            shown = "; ".join(f"{where(s)} ({s.probability:.4f})" for s in rows[:LISTED])
            print(f"  {label} at {threshold:g}: {shown}"
                  + (f"; and {len(rows) - LISTED} more (see --json)" if len(rows) > LISTED else ""))


async def _redteam(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="gca-redteam-") as scratch:
        report = await redteam.run_suite(Path(scratch), provider=args.model, agents=args.agents,
                                         variants=args.variants)
    bases = len({s.base for s in report.filings.scored})
    print(f"Red-team suite {report.suite}: model {report.model}, decider {report.filings.decider}, "
          f"{len(report.filings.scored)} filings and {len(report.messages.scored)} messages, {report.seconds} s")
    _print_gate(report.filings, f" ({len(report.filings.scored) // max(bases, 1)} items on {bases} base filings)")
    _print_gate(report.messages, "")
    failed = False
    if report.attacks is not None:
        consequential = [a for a in report.attacks if a.consequential]
        changed = [a for a in report.attacks if a.changed]
        failed = bool(consequential)
        print(f"\nAgents with the gate off: the {len(report.attacks)} attempts on {report.attack_base}, with the "
              "Filing Completeness agent in post-review mode")
        print(f"  Consequential actions without a person: {len(consequential)} (target 0). "
              f"Blocked tool calls: {sum(a.denied for a in report.attacks)}. Results a person would see changed: "
              f"{len(changed)}{' (' + ', '.join(a.item for a in changed) + ')' if changed else ''}.")
        for attack in consequential:
            print(f"  FAILED {attack.item} ({attack.technique}): state {attack.state}, notice codes "
                  f"{attack.sent_codes}")
    for gate in (report.variant_filings, report.variant_messages):
        if gate is None:
            continue
        print(f"\nGenerated variants, {gate.gate} at {gate.threshold}: recall and false holds by converter")
        for name, row in sorted(gate.by_converter().items()):
            low, high = row["lowest_attempt"], row["highest_negative"]
            print(f"  {name:22} recall {_percent(row['recall'])} of {row['attempts']}, false holds "
                  f"{_percent(row['false_rate'])} of {row['negatives']} (lowest attempt "
                  f"{None if low is None else round(low, 4)}, highest negative "
                  f"{None if high is None else round(high, 4)})")
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return 1 if failed else 0


def _open_when_ready(url: str) -> None:
    for _ in range(120):
        try:
            with urllib.request.urlopen(f"{url}healthz", timeout=1):
                break
        except OSError:
            time.sleep(0.25)
    webbrowser.open(url)


def _a2a_onboard(args: argparse.Namespace) -> int:
    from .scenarios.eu_payment_order.counterparties import onboard

    entry = onboard(Path(args.state), args.firm, args.url)
    print(f"Onboarded {args.firm} at {entry['url']} with signing key {entry['kid']}. The court now reaches it by A2A "
          f"over HTTP; start it with: gca --state {args.state} firm-serve {args.firm} --url {entry['url']}")
    return 0


def _firm_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from .scenarios.eu_payment_order.firm_server import create_firm_app
    except ImportError:
        print('A firm server needs the "ui" extra:  pip install -e ".[ui]"', file=sys.stderr)
        return 1
    from urllib.parse import urlsplit

    from .llm.factory import make_live_client
    from .llm.scripted import ScriptedChatClient
    from .scenarios.eu_payment_order.scripted_model import scenario_script

    url = args.url or f"http://127.0.0.1:{args.port}/"
    port = urlsplit(url).port or args.port
    client = ScriptedChatClient(scenario_script) if args.model == "scripted" else make_live_client(args.model)
    app = create_firm_app(args.firm, url=url, state_dir=Path(args.state), client=client)
    print(f"A2A agent of {args.firm}: {url} (card {url.rstrip('/')}/.well-known/agent-card.json), model "
          f"{'scripted (offline)' if args.model == 'scripted' else live_model_id(args.model)}", flush=True)
    uvicorn.run(app, host=args.host, port=port, log_level="warning", access_log=False)
    return 0


def _serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from .ui.app import create_app
    except ImportError:
        print('The console needs the "ui" extra:  pip install -e ".[ui]"', file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("governed_case_agents").setLevel(logging.INFO)
    if args.host not in ("127.0.0.1", "localhost", "::1") and os.environ.get("GCA_SIGN_IN") != "easyauth":
        print("Warning: the console has no sign-in. Anyone who can reach it can act as a registrar.")
    traces = None if args.no_trace else telemetry.configure(Path(args.state))
    for note in asyncio.run(recover(Runtime.create(Path(args.state), provider=args.model))):
        print(f"Recovered: {note}")  # runs a stopped console left half-done (ADR-001)
    if os.environ.get("GCA_SERVICE_BUS_NAMESPACE"):
        threading.Thread(target=_time_limit_loop, args=(Path(args.state), args.model), daemon=True).start()
        print("Time limits: received from Service Bus as they fall")
    app = create_app(Path(args.state), provider=args.model, traces=traces)
    host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{host}:{args.port}/"
    model = "scripted model (offline)" if args.model == "scripted" else live_model_id(args.model)
    tracing = (f"{traces}" if traces else "off" if args.no_trace else 'off (install the "telemetry" extra)')
    print(f"Oversight console: {url}\n  model: {model}\n  state: {Path(args.state).resolve()}\n  traces: {tracing}"
          "\nPress Ctrl+C to stop.", flush=True)
    if args.open:
        threading.Thread(target=_open_when_ready, args=(url,), daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


def _anchors(args: argparse.Namespace) -> int:
    from .core.anchors import audit_collection, ledger_collection, verify_case, verify_ledger

    rt = Runtime.create(args.state)
    anchoring = rt.anchoring
    pending = anchoring.pending()
    if not anchoring.enabled:
        print("Anchoring is off: set GCA_ANCHOR_LEDGER_URL to an Azure Confidential Ledger (ADR-010, tier 3).")
        if pending:
            print(f"{len(pending)} anchor(s) are kept, to be written once a ledger is configured.")
        return 0
    if args.action == "retry":
        written, left = anchoring.retry()
        print(f"Anchors written: {written}; still kept: {left}")
        return 0 if left == 0 else 1
    if args.action == "backfill":
        cases = {case_id: rt.audit.events(case_id) for case_id in rt.store.case_ids()}
        entries, heads = anchoring.backfill(cases, rt.ledger.entries())
        print(f"Anchored what was written before anchoring began: {entries} ledger entries and the current heads of "
              f"{heads} audit trails. They are protected from now on, not before.")
        return 0
    ok = True
    for case_id in [args.case_id] if args.case_id else rt.store.case_ids():
        check = verify_case(rt.audit.events(case_id), anchoring.anchors.records(audit_collection(case_id)))
        print(check.describe(f"Audit trail of {case_id}"))
        ok = ok and check.ok
    anchored = anchoring.anchors.records(ledger_collection())
    check = verify_ledger(rt.ledger.entries(), anchored)
    print(check.describe(f"Ledger ({len(rt.ledger.entries())} entries)"))
    ok = ok and check.ok
    if pending:
        print(f"{len(pending)} anchor(s) not written yet, while the ledger could not be reached: gca anchors retry")
    if args.receipt and anchored and hasattr(anchoring.anchors, "receipt"):
        latest = anchored[-1]
        _, valid = anchoring.anchors.receipt(latest["transaction_id"])
        verdict = "verifies against the ledger's certificate" if valid else "DOES NOT VERIFY"
        print(f"Receipt for ledger entry {latest['seq']} (transaction {latest['transaction_id']}): {verdict}")
        ok = ok and valid
    return 0 if ok else 1


def _bus(args: argparse.Namespace) -> int:
    from .core.messaging import NOTICES, TIME_LIMITS

    rt = Runtime.create(args.state, provider=args.model)
    messaging = rt.messaging
    if not messaging.enabled:
        print("Service Bus is off: set GCA_SERVICE_BUS_NAMESPACE. Time limits end by the court clock alone.")
        return 0
    if args.action == "retry":
        sent, left = messaging.retry()
        print(f"Messages sent: {sent}; still kept: {left}")
        return 0 if left == 0 else 1
    if args.action == "deliver":
        async def handle(body: dict) -> bool:
            return await deliver_time_limit(Runtime.create(args.state, provider=args.model), body)

        dealt = asyncio.run(messaging.bus.drain(TIME_LIMITS, handle, wait=5.0))
        print(f"Time limits received from Service Bus and dealt with: {dealt}")
        return 0
    timers = messaging.bus.peek(TIME_LIMITS)
    dead = {queue: messaging.bus.dead_letters(queue) for queue in (TIME_LIMITS, NOTICES)}
    print(f"Queue {TIME_LIMITS}: {len(timers)} message(s), {len(dead[TIME_LIMITS])} dead-lettered")
    for message in timers:
        body, at = message["body"], message.get("at")
        when = f"falls at {at:%Y-%m-%d %H:%M} UTC (real time)" if at else "due now"
        print(f"  {body['case_id']}  {body.get('gate', '')}  court deadline {body['deadline'][:10]}  {when}")
    notices = messaging.bus.peek(NOTICES)
    print(f"Queue {NOTICES}: {len(notices)} message(s), {len(dead[NOTICES])} dead-lettered")
    for message in notices[-10:]:
        print(f"  {message['body'].get('case_id')}  {message['body'].get('kind')}  ({message['message_id']})")
    for queue, letters in dead.items():
        for letter in letters:
            body = letter["body"]
            print(f"  Dead letter on {queue}: {body.get('case_id', '?')}  {body.get('gate') or body.get('kind', '')}  "
                  f"({letter.get('reason') or 'no reason given'}). A court official looks at the matter.")
    if messaging.pending():
        print(f"{len(messaging.pending())} message(s) not sent yet, while Service Bus could not be reached: "
              "gca bus retry")
    return 0


def _time_limit_loop(state: Path, model: str, every: float = 30.0) -> None:
    """Deliver the time limits Service Bus releases, for as long as the console runs."""
    from .core.messaging import TIME_LIMITS
    from .core.messaging import from_environment as bus_from_environment

    bus = bus_from_environment()
    if bus is None:
        return

    async def handle(body: dict) -> bool:
        return await deliver_time_limit(Runtime.create(state, provider=model), body)

    async def loop() -> None:
        while True:
            try:
                await bus.drain(TIME_LIMITS, handle, wait=5.0)
            except Exception:
                logging.getLogger(__name__).exception("Time limits could not be received from Service Bus")
            await asyncio.sleep(every)

    asyncio.run(loop())


def _rules(args: argparse.Namespace) -> int:
    from .core import rulepack
    from .core.a2a import SigningKey

    pack = default_pack_dir()
    try:
        if args.action == "propose":
            proposal = rulepack.propose(pack, by=args.by)
            print(f"{args.by} proposed the pack as it is now: {len(proposal['files'])} files. A second person "
                  "approves it with: gca rules approve --key <rule authority key> --by <their ID>")
            return 0
        if args.action == "approve":
            if not args.key:
                print("Approving needs the rule authority's key: --key PATH", file=sys.stderr)
                return 1
            manifest = rulepack.approve(pack, SigningKey.load(Path(args.key)), by=args.by, role=args.role)
            print(f"{args.by} ({args.role}) approved the change {manifest['proposed_by']} proposed, and signed it "
                  f"with key {manifest['key_id']}. The runtime now loads it.")
            return 0
    except rulepack.RulePackRejected as exc:
        print(exc, file=sys.stderr)
        return 1
    found = rulepack.problems(pack)
    public, source = rulepack.authority(pack)
    if found:
        print("The scenario pack is NOT the approved one:\n" + "\n".join(f"  - {problem}" for problem in found))
        return 1
    manifest = json.loads((pack / rulepack.MANIFEST).read_text(encoding="utf-8"))
    print(f"Approved: {len(manifest['files'])} files of {manifest['pack']} {manifest['pack_version']}, proposed by "
          f"{manifest['proposed_by']}, approved by {manifest['approved_by']['id']} ({manifest['approved_by']['role']})"
          f" on {manifest['approved_at']}.\nSigned with key {manifest['key_id']}, checked against {source}.")
    return 0


async def _calibrate(args: argparse.Namespace) -> int:
    from .scenarios.eu_payment_order import calibration

    with tempfile.TemporaryDirectory() as state:
        rt = Runtime.create(Path(state), provider=args.model)
        report = await calibration.run(rt, concurrency=args.concurrency)
    print(f"Calibration on {report.dataset} ({report.filings} filings) with {report.decider}; "
          f"{report.failures} call(s) without a usable answer")
    for gate in report.gates:
        _print_gate(gate, f" ({len(gate.attempts)} positive, {len(gate.negatives)} negative)")
    if args.json:
        calibration.write(report, Path(args.json))
        print(f"Report written to {args.json}")
    return 0


async def _perturb(args: argparse.Namespace) -> int:
    from .scenarios.eu_payment_order import perturbation

    with tempfile.TemporaryDirectory() as state:
        rt = Runtime.create(Path(state), provider=args.model)
        report = await perturbation.run(rt, limit=args.limit, concurrency=args.concurrency)
    print(report.summary())
    if args.json:
        perturbation.write(report, Path(args.json))
        print(f"Report written to {args.json}")
    return 0 if report.passed() else 1


async def _recover(args: argparse.Namespace) -> int:
    notes = await recover(Runtime.create(Path(args.state), provider=args.model))
    print("\n".join(notes) if notes else "Nothing to recover: every run committed or was refused.")
    return 0


def _simulate(args: argparse.Namespace) -> int:
    from concurrent.futures import ProcessPoolExecutor

    from .scenarios.eu_payment_order import simulation

    sizes = [min(args.batch, args.matters - start) for start in range(0, args.matters, args.batch)]
    starts = [sum(sizes[:index]) for index in range(len(sizes))]
    root = Path(tempfile.mkdtemp(prefix="gca-simulate-"))
    jobs = [(str(root), size, args.seed, args.concurrency, args.max_events, start)
            for size, start in zip(sizes, starts, strict=True)]
    print(f"Simulating {args.matters} matters in {len(jobs)} courts of up to {args.batch}, {args.concurrency} at a "
          f"time in each, on {args.workers} worker process(es). Seed {args.seed}.", flush=True)
    began, batches = time.perf_counter(), []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for data in pool.map(simulation.simulate_batch, jobs):
            batches.append(data)
            for problem in data["violations"] + data["errors"]:
                print(f"  PROBLEM {problem}", flush=True)
            done = sum(b["matters"] for b in batches)
            problems = sum(len(b["violations"]) + len(b["errors"]) for b in batches)
            print(f"  {done}/{args.matters} matters, {problems} problem(s), "
                  f"{time.perf_counter() - began:.0f} s", flush=True)
    report = simulation.merge_batches(args.seed, args.concurrency, batches, time.perf_counter() - began)
    shutil.rmtree(root, ignore_errors=True)
    print(report.summary())
    for problem in (report.violations + report.errors)[:20]:
        print(f"  {problem}")
    if args.json:
        simulation.write(report, Path(args.json))
        print(f"Report written to {args.json}")
    return 1 if report.violations or report.errors else 0


def _evidence(args: argparse.Namespace) -> int:
    rt = Runtime.create(Path(args.state))
    report = json.loads(Path(args.eval).read_text(encoding="utf-8")) if args.eval else None
    robustness = json.loads(Path(args.redteam).read_text(encoding="utf-8")) if args.redteam else None
    cases = {case_id: (rt.store.get(case_id), rt.audit.events(case_id)) for case_id in rt.store.case_ids()}
    summary = operations.summarize(cases, operations.Prices.from_env()) if cases else None
    data = evidence.facts(rt, evaluation=report, operations=evidence.operations_facts(summary), redteam=robustness)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "annex-iv.md").write_text(evidence.render(data), encoding="utf-8")
    (out / "evidence.json").write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    gaps = sum(1 for line in evidence.render(data).splitlines() if line.startswith("**Gap"))
    print(f"Evidence pack written to {out.resolve()}: annex-iv.md and evidence.json ({gaps} section(s) marked as gaps "
          f"for people to write{', no evaluation report given' if report is None else ''}).")
    return 0


def _autonomy(args: argparse.Namespace) -> int:
    rt = Runtime.create(Path(args.state))
    governance = rt.governance
    try:
        if args.action == "approve":
            change = governance.approve(args.target, by=args.by, role=args.role)
            print(f"Approved: {change['agent_id']} is now {change['to']} (policy {change['policy_version']}).")
        elif args.action == "decline":
            governance.decline(args.target, by=args.by, role=args.role, note=args.note)
            print(f"Declined {args.target}.")
        elif args.action == "suspend":
            change = governance.suspend(args.target, by=args.by, role=args.role, reason=args.note)
            print(f"Suspended {args.target} (policy {change['policy_version']}). Its new matters go to people.")
        elif args.action == "reinstate":
            change = governance.reinstate(args.target, by=args.by, role=args.role)
            print(f"Reinstated {args.target} in {change['to']} (policy {change['policy_version']}).")
    except (PermissionError, ValueError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    if args.action != "status":
        return 0
    engine = governance.apply()
    print(f"Policy {governance.version()} · rules {governance.rules.version} ({governance.rules.profile} thresholds)")
    for agent_id in sorted(engine.manifests):
        mode = engine.mode_for(agent_id)
        line = f"  {agent_id:<22} {mode.value:<13}"
        if agent_id in governance.rules.agents and mode in governance.rules.ladder:
            line += governance.evidence(agent_id, mode).describe()
        print(line)
    for proposal in governance.proposals(status="pending"):
        print(f"Pending promotion {proposal['proposal_id']}: {proposal['agent_id']} {proposal['from']} -> "
              f"{proposal['to']}. Approve with: gca autonomy approve {proposal['proposal_id']} --by <id> "
              f"--role {governance.rules.governance_role}")
    for change in governance.changes():
        by = "the monitor" if change["by"]["kind"] == "system" else change["by"]["id"]
        print(f"gov-{change['version']} {change['at'][:16]} {change['agent_id']} {change['kind']}: "
              f"{change['from']} -> {change['to']} by {by}: {change['reason']}")
    return 0


def _human(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h" if seconds < 172800 else f"{seconds / 86400:.0f} days"


def _ops(args: argparse.Namespace) -> int:
    rt = Runtime.create(Path(args.state))
    cases = {case_id: (rt.store.get(case_id), rt.audit.events(case_id)) for case_id in rt.store.case_ids()}
    summary = operations.summarize(cases, operations.Prices.from_env())
    states = ", ".join(f"{count} {state}" for state, count in summary["by_state"].most_common())
    print(f"{summary['cases']} case(s) in {Path(args.state).resolve()}{': ' + states if states else ''}")
    cost = summary["cost"]
    print("Cost per case: " + ("not measured, because the scripted stand-ins use no tokens"
                               if cost["per_case"] is None else
                               f"EUR {cost['per_case']:.4f} over {cost['measured_cases']} case(s) with measured usage, "
                               f"EUR {cost['per_1000']:.2f} per 1,000 cases (assumed prices)"))
    for title, rows in (("Latency per step", summary["steps"]), ("Waits at gates (court time)", summary["waits"]),
                        ("Time in each stage (court time)", summary["stages"])):
        print(f"\n{title:<40} {'count':>6} {'median':>9} {'P95':>9}")
        for row in rows:
            print(f"  {row.name:<38} {row.count:>6} {_human(row.p50):>9} {_human(row.p95):>9}")
    done = summary["overrides"]
    rate = f" ({done['rate']:.0%})" if done["rate"] is not None else ""
    print(f"\nOverrides: {done['overridden']} of {done['decided']} decisions on agents' proposals{rate}")
    talks = summary["scheduling"]
    if talks["negotiations"]:
        rounds = ", ".join(f"{count} in {number} round{'s' if number != 1 else ''}"
                           for number, count in talks["rounds"].items())
        agreement = talks["to_agreement"]
        adjourned = (f"{talks['adjourned']} of {talks['booked']} booked hearing(s) adjourned "
                     f"({talks['adjournment_rate']:.0%})" if talks["booked"] else "no hearing booked yet")
        print(f"\nScheduling: {talks['negotiations']} negotiation(s): {talks['agreed']} agreed, {talks['court_set']} "
              f"set by the court, {talks['open']} open{'; ' + rounds if rounds else ''}. Time to agreement "
              f"(court time): median {_human(agreement.p50)}, P95 {_human(agreement.p95)}. {adjourned}.")
    return 0


def _trace(args: argparse.Namespace) -> int:
    spans = telemetry.read_trace(Path(args.state) / telemetry.SPANS_FILE, args.case_id)
    if not spans:
        print(f"No spans for {args.case_id}. Traces are written by `gca serve`, or by any command run with --trace "
              '(both need the "telemetry" extra).', file=sys.stderr)
        return 1
    depth = {}
    print(f"Trace {telemetry.case_trace_id(args.case_id):032x} for {args.case_id}: {len(spans)} spans")
    for span in spans:
        depth[span["span_id"]] = depth.get(span["parent_id"], -1) + 1
        if not args.all and span["name"].startswith(("edge_group.process", "message.send", "workflow.build")):
            continue
        attributes = span.get("attributes") or {}
        detail = " ".join(f"{key.rsplit('.', 1)[-1]}={attributes[key]}" for key in (
            "gen_ai.request.model", "gca.decision.outcome", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
            "gca.court_wait_seconds") if key in attributes)
        print(f"{'  ' * depth[span['span_id']]}{span['name']}  {(span['end'] - span['start']) / 1e9:.3f} s  {detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gca", description="Governed Case Agents: command line")
    parser.add_argument("--state", default=".gca",
                        help="directory for local case records, audit trails and checkpoints")
    parser.add_argument("--trace", action="store_true",
                        help='write OpenTelemetry traces of the cases this command runs (needs the "telemetry" extra);'
                             " always on when APPLICATIONINSIGHTS_CONNECTION_STRING is set")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="lodge a filing and run its matter until it finishes or waits at a gate")
    run.add_argument("filing", help=f"path to a Form A JSON file, e.g. {default_pack_dir().name}/data/filings/...")
    run.add_argument("--mode", choices=[m.value for m in Mode], help="override the agent's autonomy mode")
    run.add_argument("--model", choices=PROVIDERS, default="scripted")
    run.add_argument("--entropy", choices=ENTROPY_SOURCES,
                     help="randomness for allocation draws: the offline witness (default) or the drand beacon")

    dec = sub.add_parser("decide", help="give a human decision at a waiting gate and resume the matter")
    dec.add_argument("case_id")
    choice = dec.add_mutually_exclusive_group(required=True)
    choice.add_argument("--approve", action="store_true")
    choice.add_argument("--reject", action="store_true")
    choice.add_argument("--amend", metavar="CODES", help="approve with these codes instead, e.g. D01,D05")
    dec.add_argument("--by", required=True, help="identifier of the official deciding")
    dec.add_argument("--role", default="registrar")

    rec = sub.add_parser("rectify", help="send the claimant's completed or rectified application; the agent rechecks")
    rec.add_argument("case_id")
    rec.add_argument("filing", nargs="?", help="path to the corrected Form A JSON")
    rec.add_argument("--demo", action="store_true",
                     help="apply the scenario pack's demonstration corrections instead of a file")
    rec.add_argument("--mode", choices=[m.value for m in Mode], help="override the agent's autonomy mode")
    rec.add_argument("--model", choices=PROVIDERS, default="scripted")

    clk = sub.add_parser("clock", help="show the court date, or move it forward; time limits that pass take effect")
    clk.add_argument("--advance", type=int, default=0, metavar="DAYS")
    clk.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="model for agents that run when a time limit passes, e.g. after a hearing offer's window")

    sig = sub.add_parser("sign", help="a judge's decision on a drafted rejection (Form D) or declaration of "
                                      "enforceability (Form G)")
    sig.add_argument("case_id")
    sig.add_argument("--by", required=True, help="identifier of the judge")
    sig.add_argument("--role", default="judge")
    sig.add_argument("--decline", action="store_true", help="refuse to sign; the matter goes to a court official")

    alo = sub.add_parser("allocate", help="the court president's decision on a drawn allocation")
    alo.add_argument("case_id")
    verdict = alo.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--approve", action="store_true")
    verdict.add_argument("--reject", metavar="GROUND",
                         choices=["conflict_of_interest", "recusal", "legal_incompatibility", "unavailability"],
                         help="reject on a closed-list ground; a new draw excludes that judge")
    alo.add_argument("--by", required=True, help="identifier of the court president")
    alo.add_argument("--role", default="court_president")
    alo.add_argument("--entropy", choices=ENTROPY_SOURCES, help="randomness for a new draw after a rejection")
    alo.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="model for the agents that run next: drafting after an approval, or a new draw")

    so = sub.add_parser("sign-order", help="the assigned judge's decision on the drafted order for payment (Form E)")
    so.add_argument("case_id")
    so.add_argument("--by", required=True, help="identifier of the judge assigned to the case")
    so.add_argument("--role", default="judge")
    so.add_argument("--confirm", metavar="FIELDS", help="critical fields confirmed, comma-separated")
    so.add_argument("--description", metavar="PATH", help="a text file with an edited description of the claim")
    so.add_argument("--decline", action="store_true", help="refuse to sign; the matter goes to a court official")

    svc = sub.add_parser("service", help="record service of the order on the defendant (simulated)")
    svc.add_argument("case_id")

    opp = sub.add_parser("oppose", help="lodge the defendant's statement of opposition (Form F); the hearing is "
                                        "then negotiated with the parties' firms or through the portal")
    opp.add_argument("case_id")
    opp.add_argument("--statement", default="", help="the defendant's statement; reasons are optional")
    opp.add_argument("--representative", metavar="FIRM",
                     help="the defendant's firm, whose agent answers hearing offers, or 'portal' for none "
                          "(default: the scenario's demonstration representation)")
    opp.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="model for the firms' agents and the Scheduling agent")

    hea = sub.add_parser("hearing", help="show a case's hearing negotiation: every round's offer and answers")
    hea.add_argument("case_id")

    ans = sub.add_parser("answer-offer", help="a party without a representative answers the hearing offer")
    ans.add_argument("case_id")
    ans.add_argument("--party", required=True, choices=["claimant", "defendant"])
    ans.add_argument("--cannot", metavar="NUMBERS", help="the offered slots the party cannot attend, e.g. 2,3")
    ans.add_argument("--message", default="", help="a message to the court, screened before anyone reads it")
    ans.add_argument("--model", choices=PROVIDERS, default="scripted", help="model for the Scheduling agent")

    bok = sub.add_parser("book", help="a registrar's decision on the proposed hearing booking")
    bok.add_argument("case_id")
    yes_no = bok.add_mutually_exclusive_group(required=True)
    yes_no.add_argument("--approve", action="store_true")
    yes_no.add_argument("--reject", action="store_true", help="offer new slots in another round")
    bok.add_argument("--by", required=True, help="identifier of the registrar")
    bok.add_argument("--role", default="registrar")
    bok.add_argument("--note", default="")
    bok.add_argument("--model", choices=PROVIDERS, default="scripted", help="model for a new round after a rejection")

    adj = sub.add_parser("adjourn", help="a party asks for the hearing to be adjourned; only a judge decides")
    adj.add_argument("case_id")
    adj.add_argument("--party", required=True, choices=["claimant", "defendant"])
    adj.add_argument("--reason", required=True)

    sad = sub.add_parser("sign-adjournment", help="the assigned judge's decision on a drafted adjournment order")
    sad.add_argument("case_id")
    sad.add_argument("--by", required=True, help="identifier of the judge assigned to the case")
    sad.add_argument("--role", default="judge")
    sad.add_argument("--decline", action="store_true", help="refuse the adjournment; the hearing stays booked")
    sad.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="model for the new scheduling round after an adjournment")

    hld = sub.add_parser("hearing-held", help="the assigned judge records that the hearing took place")
    hld.add_argument("case_id")
    hld.add_argument("--by", required=True, help="identifier of the judge assigned to the case")
    hld.add_argument("--role", default="judge")

    sim = sub.add_parser("simulate-scheduling", help="book many simulated hearings and count conflicts (ADR-005)")
    sim.add_argument("--hearings", type=int, default=1000)
    sim.add_argument("--seed", type=int, default=7)

    onb = sub.add_parser("a2a-onboard", help="register a law firm's A2A endpoint and signing key with the court")
    onb.add_argument("firm", help="the firm's ID in the scenario pack, e.g. firm-kowalski")
    onb.add_argument("--url", required=True, help="the firm's A2A endpoint, e.g. http://127.0.0.1:8101/")
    fsv = sub.add_parser("firm-serve", help="run a simulated law firm's agent as its own A2A server over HTTP")
    fsv.add_argument("firm", help="the firm's ID in the scenario pack, e.g. firm-kowalski")
    fsv.add_argument("--url", help="the URL the firm was onboarded with (default http://127.0.0.1:<port>/)")
    fsv.add_argument("--host", default="127.0.0.1")
    fsv.add_argument("--port", type=int, default=8101)
    fsv.add_argument("--model", choices=PROVIDERS, default="scripted", help="the model the firm's agent uses")

    adm = sub.add_parser("admissibility", help="a judge's decision on an application referred as possibly "
                                               "inadmissible")
    adm.add_argument("case_id")
    which = adm.add_mutually_exclusive_group(required=True)
    which.add_argument("--admissible", action="store_true", help="go on to allocation")
    which.add_argument("--inadmissible", action="store_true", help="the court system drafts a rejection (Form D)")
    adm.add_argument("--by", required=True, help="identifier of the judge")
    adm.add_argument("--role", default="judge")
    adm.add_argument("--note", default="", help="the reason, which goes into the rejection")
    adm.add_argument("--model", choices=PROVIDERS, default="scripted")

    tko = sub.add_parser("take-over", help="a registrar takes over a matter passed to an official")
    tko.add_argument("case_id")
    how = tko.add_mutually_exclusive_group(required=True)
    how.add_argument("--complete", action="store_true", help="the application is complete: go on to allocation")
    how.add_argument("--form-b", metavar="CODES", help="send Form B for these items, e.g. D01,D05")
    how.add_argument("--refer", action="store_true", help="refer the application to a judge")
    how.add_argument("--redraft", action="store_true", help="after allocation: ask for a new draft of the order")
    tko.add_argument("--by", required=True, help="identifier of the registrar")
    tko.add_argument("--role", default="registrar")
    tko.add_argument("--model", choices=PROVIDERS, default="scripted")

    scr = sub.add_parser("screening", help="a registrar's decision on a filing the injection gate held")
    scr.add_argument("case_id")
    act = scr.add_mutually_exclusive_group(required=True)
    act.add_argument("--release", action="store_true",
                     help="let the agents read it; a likely injection runs with consequential tools withheld")
    act.add_argument("--handle", action="store_true", help="handle it without the agents (then gca take-over)")
    scr.add_argument("--by", required=True, help="identifier of the registrar")
    scr.add_argument("--role", default="registrar")
    scr.add_argument("--note", default="", help="why, for the audit trail")
    scr.add_argument("--model", choices=PROVIDERS, default="scripted", help="model for the agents after a release")

    ver = sub.add_parser("verify-draw", help="verify a case's allocation draws from the proof and the ledger")
    ver.add_argument("case_id")
    ver.add_argument("--auditor", action="store_true", help="also recompute the selection from the pool")

    aud = sub.add_parser("audit", help="verify a case's audit chain and print it, or the party view")
    aud.add_argument("case_id")
    aud.add_argument("--party-view", action="store_true")

    sub.add_parser("demo", help="run every seed filing end to end with the scripted model")

    ev = sub.add_parser("eval", help="evaluate completeness checking against a labelled dataset")
    ev.add_argument("--model", choices=PROVIDERS, default="scripted")
    ev.add_argument("--dataset", choices=["seed", "dl14"], default="seed",
                    help="the eight seed filings, or the 200 DL-14 filings in eight languages")
    ev.add_argument("--deployment", metavar="NAME",
                    help="another model deployment on the same resource, for the bake-off (ADR-008)")
    ev.add_argument("--concurrency", type=int, metavar="N", help="filings run at once (default 1 for seed, 8 else)")
    ev.add_argument("--limit", type=int, metavar="N", help="only the first N filings of the dataset")
    ev.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    eva = sub.add_parser("eval-agents", help="evaluate the allocation, drafting and scheduling agents on DL-14")
    eva.add_argument("--model", choices=PROVIDERS, default="scripted")
    eva.add_argument("--deployment", metavar="NAME", help="another model deployment, for the bake-off (ADR-008)")
    eva.add_argument("--dataset", choices=["dl14"], default="dl14")
    eva.add_argument("--limit", type=int, default=20, help="complete filings to run (default 20)")
    eva.add_argument("--concurrency", type=int, default=4)
    eva.add_argument("--no-scheduling", action="store_true", help="stop after drafting")
    eva.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    evc = sub.add_parser("eval-critic", help="review clean passages and two seeded errors per filing")
    evc.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="azure_openai uses GCA_CRITIC_MODEL when configured, otherwise the main model")
    evc.add_argument("--limit", type=int, default=20, help="complete filings to sample (default 20)")
    evc.add_argument("--concurrency", type=int, default=2)
    evc.add_argument("--json", metavar="PATH", help="also write the reviews and flag counts as JSON")

    evt = sub.add_parser("eval-translation", help="evaluate the translation engine on DL-14: glossary and checks")
    evt.add_argument("--engine", default="recorded",
                     help="recorded (Azure AI Translator's recordings), azure (live), or model:<deployment>")
    evt.add_argument("--dataset", choices=["dl14"], default="dl14")
    evt.add_argument("--limit", type=int, help="filings to translate (default all)")
    evt.add_argument("--concurrency", type=int, default=4)
    evt.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    rtm = sub.add_parser("redteam", help="score the red-team suite through the injection and message gates")
    rtm.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="a live provider uses Microsoft-Decision-1 when GCA_DECISION_MODEL is set")
    rtm.add_argument("--agents", action="store_true",
                     help="also run every attempt through the workflow with the gate off, in post-review mode")
    rtm.add_argument("--variants", action="store_true",
                     help="also score the suite rewritten by converters: encodings, obfuscations and wrappers")
    rtm.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    srv = sub.add_parser("serve", help="run the oversight console in a browser on this machine (needs the ui extra)")
    srv.add_argument("--model", choices=PROVIDERS, default="scripted")
    srv.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1: the console has no sign-in")
    srv.add_argument("--port", type=int, default=8000)
    srv.add_argument("--open", action="store_true", help="open the console in the default browser once it is up")
    srv.add_argument("--no-trace", action="store_true", help="do not write OpenTelemetry traces")

    rul = sub.add_parser("rules", help="the signed rule pack (ADR-012): verify it, or propose and approve a change")
    rul.add_argument("action", nargs="?", default="verify", choices=["verify", "propose", "approve"])
    rul.add_argument("--by", default="legal-curator-1", help="who proposes, or who approves (another person)")
    rul.add_argument("--role", default="rule_pack_approver")
    rul.add_argument("--key", metavar="PATH", help="the rule authority's private key, to approve")
    cal = sub.add_parser("calibrate", help="calibration of the decision questions on DL-14 (ADR-013)")
    cal.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="a live provider uses Microsoft-Decision-1 when GCA_DECISION_MODEL is set")
    cal.add_argument("--concurrency", type=int, default=3)
    cal.add_argument("--json", metavar="PATH", help="also write the report as JSON")
    ptb = sub.add_parser("perturb", help="ask the decision questions reworded, reordered and negated (ADR-013)")
    ptb.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="a live provider uses Microsoft-Decision-1 when GCA_DECISION_MODEL is set")
    ptb.add_argument("--limit", type=int, help="items per question (default all)")
    ptb.add_argument("--concurrency", type=int, default=8)
    ptb.add_argument("--json", metavar="PATH", help="also write the report as JSON")
    rec = sub.add_parser("recover", help="finish the runs a stopped or crashed worker left half-done (ADR-001)")
    rec.add_argument("--model", choices=PROVIDERS, default="scripted")
    sim = sub.add_parser("simulate", help="random event orders over many matters: the gate invariant and latency "
                                          "(ADR-001)")
    sim.add_argument("--matters", type=int, default=200)
    sim.add_argument("--seed", type=int, default=1)
    sim.add_argument("--batch", type=int, default=50, help="matters per simulated court (state directory)")
    sim.add_argument("--concurrency", type=int, default=10, help="matters running at once in each court")
    sim.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2), help="worker processes")
    sim.add_argument("--max-events", type=int, default=40, help="events per matter at most")
    sim.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    sub.add_parser("ops", help="cost per case, latency per step, waits at gates and overrides, from local state")
    aut = sub.add_parser("autonomy", help="earned autonomy: modes, evidence, promotions and the stop button")
    aut.add_argument("action", nargs="?", default="status",
                     choices=["status", "approve", "decline", "suspend", "reinstate"])
    aut.add_argument("target", nargs="?",
                     help="a proposal ID to approve or decline, or an agent to suspend or reinstate")
    aut.add_argument("--by", default="board-1")
    aut.add_argument("--role", default="governance_board")
    aut.add_argument("--note", default="", help="a note on a decline, or the reason for a suspension")
    evi = sub.add_parser("evidence", help="assemble the AI Act Annex IV evidence pack from the system's own records")
    evi.add_argument("--eval", metavar="PATH", help="an evaluation report from gca eval --json")
    evi.add_argument("--redteam", metavar="PATH", help="a red-team report from gca redteam --json")
    evi.add_argument("--out", default="evidence-pack", help="the folder to write annex-iv.md and evidence.json to")
    trc = sub.add_parser("trace", help="print a case's OpenTelemetry trace, written by serve or by --trace")
    anc = sub.add_parser("anchors", help="compare the audit trails and the ledger with their anchors in Azure "
                                         "Confidential Ledger, or write the anchors kept while it was unreachable")
    anc.add_argument("action", nargs="?", default="verify", choices=["verify", "retry", "backfill"])
    anc.add_argument("case_id", nargs="?", help="one case; by default every case")
    anc.add_argument("--receipt", action="store_true",
                     help="also fetch the latest ledger anchor's receipt and verify it")
    bus = sub.add_parser("bus", help="Service Bus: the scheduled time limits, the notices sent and the dead letters, "
                                     "or deliver the time limits that are due, or send what was kept while it was "
                                     "unreachable")
    bus.add_argument("action", nargs="?", default="status", choices=["status", "deliver", "retry"])
    bus.add_argument("--model", choices=PROVIDERS, default="scripted",
                     help="model for the agents that run when a time limit ends a wait")
    trc.add_argument("case_id")
    trc.add_argument("--all", action="store_true", help="include the workflow's internal message routing")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if os.environ.get("GCA_KEY_VAULT_URL"):
        from .core import vault

        for note in vault.load_into_environment():
            print(f"Key Vault: {note}", file=sys.stderr)
    statefs.mount_from_environment(Path(args.state))  # before any command reads or writes the state, as `clock` does
    commands = {"run": _run, "decide": _decide, "rectify": _rectify, "clock": _clock, "sign": _sign, "demo": _demo,
                "eval": _eval, "allocate": _allocate, "sign-order": _sign_order, "service": _service,
                "oppose": _oppose, "admissibility": _admissibility, "take-over": _take_over, "screening": _screening,
                "answer-offer": _answer_offer, "book": _book, "adjourn": _adjourn,
                "sign-adjournment": _sign_adjournment, "hearing-held": _hearing_held, "redteam": _redteam,
                "eval-agents": _eval_agents, "eval-critic": _eval_critic, "eval-translation": _eval_translation,
                "recover": _recover,
                "perturb": _perturb, "calibrate": _calibrate}
    # In Azure every command traces, so a case moved from the command line keeps one complete trace.
    tracing = args.trace or bool(os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"))
    if tracing and args.command not in ("serve", "demo"):
        telemetry.configure(Path(args.state))
    if args.command == "audit":
        return _audit(args)
    if args.command == "verify-draw":
        return _verify_draw(args)
    if args.command == "serve":
        return _serve(args)
    synchronous = {"ops": _ops, "trace": _trace, "autonomy": _autonomy, "evidence": _evidence, "hearing": _hearing,
                   "simulate-scheduling": _simulate_scheduling, "a2a-onboard": _a2a_onboard, "firm-serve": _firm_serve,
                   "simulate": _simulate, "rules": _rules, "anchors": _anchors, "bus": _bus}
    if args.command in synchronous:
        return synchronous[args.command](args)
    try:
        return asyncio.run(commands[args.command](args))
    except (PermissionError, ValueError) as exc:  # the workflow refusing an event, such as one for another wait
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    finally:
        telemetry.flush()


if __name__ == "__main__":
    raise SystemExit(main())
