"""Command line for the walking skeleton: lodge filings, decide at gates, inspect audit trails, demo, evaluate, and
serve the oversight console."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import textwrap
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

from .core import telemetry
from .core.audit import party_view
from .core.clock import CourtClock
from .core.draw import audit_draws, verify
from .core.policy import Mode
from .llm.factory import PROVIDERS, live_model_id
from .scenarios.eu_payment_order import default_pack_dir, evidence, operations
from .scenarios.eu_payment_order.evaluation import TARGETS, evaluate_completeness
from .scenarios.eu_payment_order.models import (
    AdmissibilityDecision,
    AdmissibilityRequest,
    AllocationDecision,
    AllocationRequest,
    Filing,
    GateDecision,
    OppositionRequest,
    OrderDecision,
    OrderRequest,
    RectificationRequest,
    ScreeningDecision,
    ScreeningRequest,
    ServiceRequest,
    SignatureDecision,
    SignatureRequest,
    Takeover,
    apply_corrections,
)
from .scenarios.eu_payment_order.runtime import ENTROPY_SOURCES, Runtime
from .scenarios.eu_payment_order.workflow import (
    MatterRun,
    day,
    decide,
    decide_admissibility,
    decide_allocation,
    due_time_limits,
    expire_time_limit,
    lodge_opposition,
    record_service,
    rectify,
    review_screening,
    sign,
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
        print(f"  The defendant may oppose until {day(run.waiting.deadline)}: gca oppose {run.case_id}")
        print("  Or let the time limit pass: gca clock --advance 31")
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
    _print_run(await lodge_opposition(Runtime.create(args.state), args.case_id, args.statement))
    return 0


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
    rt = Runtime.create(args.state)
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
    with tempfile.TemporaryDirectory(prefix="gca-eval-") as scratch:
        report = await evaluate_completeness(Path(scratch), provider=args.model)
    print(f"Completeness evaluation, model {report.model}, {len(report.results)} labelled filings\n")
    print(f"{'Case':<15} {'Expected':<15} {'Predicted':<16} {'Expected codes':<16} {'Predicted codes':<16} "
          f"{'Check':<7} {'Confidence':<11} Injection gate")
    for r in report.results:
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


def _open_when_ready(url: str) -> None:
    for _ in range(120):
        try:
            with urllib.request.urlopen(f"{url}healthz", timeout=1):
                break
        except OSError:
            time.sleep(0.25)
    webbrowser.open(url)


def _serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from .ui.app import create_app
    except ImportError:
        print('The console needs the "ui" extra:  pip install -e ".[ui]"', file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("governed_case_agents").setLevel(logging.INFO)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("Warning: the console has no sign-in. Anyone who can reach it can act as a registrar.")
    traces = None if args.no_trace else telemetry.configure(Path(args.state))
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


def _evidence(args: argparse.Namespace) -> int:
    rt = Runtime.create(Path(args.state))
    report = json.loads(Path(args.eval).read_text(encoding="utf-8")) if args.eval else None
    cases = {case_id: (rt.store.get(case_id), rt.audit.events(case_id)) for case_id in rt.store.case_ids()}
    summary = operations.summarize(cases, operations.Prices.from_env()) if cases else None
    data = evidence.facts(rt, evaluation=report, operations=evidence.operations_facts(summary))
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
    parser = argparse.ArgumentParser(prog="gca", description="Governed Case Agents: walking skeleton CLI")
    parser.add_argument("--state", default=".gca",
                        help="directory for local case records, audit trails and checkpoints")
    parser.add_argument("--trace", action="store_true",
                        help='write OpenTelemetry traces of the cases this command runs (needs the "telemetry" extra)')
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

    sig = sub.add_parser("sign", help="a judge's decision on a drafted rejection (Form D)")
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

    opp = sub.add_parser("oppose", help="lodge the defendant's statement of opposition (Form F)")
    opp.add_argument("case_id")
    opp.add_argument("--statement", default="", help="the defendant's statement; reasons are optional")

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

    ev = sub.add_parser("eval", help="evaluate completeness checking against the labelled seed filings")
    ev.add_argument("--model", choices=PROVIDERS, default="scripted")
    ev.add_argument("--json", metavar="PATH", help="also write the report as JSON")

    srv = sub.add_parser("serve", help="run the oversight console in a browser on this machine (needs the ui extra)")
    srv.add_argument("--model", choices=PROVIDERS, default="scripted")
    srv.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1: the console has no sign-in")
    srv.add_argument("--port", type=int, default=8000)
    srv.add_argument("--open", action="store_true", help="open the console in the default browser once it is up")
    srv.add_argument("--no-trace", action="store_true", help="do not write OpenTelemetry traces")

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
    evi.add_argument("--out", default="evidence-pack", help="the folder to write annex-iv.md and evidence.json to")
    trc = sub.add_parser("trace", help="print a case's OpenTelemetry trace, written by serve or by --trace")
    trc.add_argument("case_id")
    trc.add_argument("--all", action="store_true", help="include the workflow's internal message routing")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    commands = {"run": _run, "decide": _decide, "rectify": _rectify, "clock": _clock, "sign": _sign, "demo": _demo,
                "eval": _eval, "allocate": _allocate, "sign-order": _sign_order, "service": _service,
                "oppose": _oppose, "admissibility": _admissibility, "take-over": _take_over, "screening": _screening}
    if args.trace and args.command not in ("serve", "demo"):
        telemetry.configure(Path(args.state))
    if args.command == "audit":
        return _audit(args)
    if args.command == "verify-draw":
        return _verify_draw(args)
    if args.command == "serve":
        return _serve(args)
    if args.command in ("ops", "trace", "autonomy", "evidence"):
        return {"ops": _ops, "trace": _trace, "autonomy": _autonomy, "evidence": _evidence}[args.command](args)
    try:
        return asyncio.run(commands[args.command](args))
    finally:
        telemetry.flush()


if __name__ == "__main__":
    raise SystemExit(main())
