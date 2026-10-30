"""Command line for the walking skeleton: lodge filings, decide at gates, inspect audit trails, demo, evaluate."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import textwrap
from datetime import datetime
from pathlib import Path

from .core.audit import party_view
from .core.policy import Mode
from .llm.factory import PROVIDERS
from .scenarios.eu_payment_order import default_pack_dir
from .scenarios.eu_payment_order.evaluation import TARGETS, evaluate_completeness
from .scenarios.eu_payment_order.models import Filing, GateDecision
from .scenarios.eu_payment_order.runtime import Runtime
from .scenarios.eu_payment_order.workflow import MatterRun, decide, start_matter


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


async def _run(args: argparse.Namespace) -> int:
    rt = Runtime.create(args.state, provider=args.model, mode=args.mode)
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
    rt = Runtime.create(state)
    labels = json.loads((rt.pack_dir / "data" / "labels.json").read_text(encoding="utf-8"))
    print(f"Scripted model, pre-approval mode, every gate approved by 'registrar-demo'. State: {state}\n")
    print(f"{'Case':<15} {'Expected':<15} {'Gate':<6} {'Final state':<22} {'Form B':<7} {'Blocked':<8} Audit")
    for case_id in sorted(labels):
        path = rt.pack_dir / "data" / "filings" / f"{case_id}.json"
        run = await start_matter(rt, Filing.model_validate_json(path.read_text(encoding="utf-8")))
        gated = run.gate is not None
        blocked = run.gate.security_events if gated else 0
        if gated:
            run = await decide(rt, case_id, GateDecision(decision="approve", by="registrar-demo"))
        sent = any(m["kind"] == "form_b_notice" for m in rt.store.outbox(case_id))
        verified = "ok" if rt.audit.verify(case_id).ok else "BROKEN"
        print(f"{case_id:<15} {labels[case_id]['status']:<15} {'yes' if gated else 'no':<6} {run.state:<22} "
              f"{'sent' if sent else '-':<7} {blocked or '-'!s:<8} {verified}")
    print("\nWhat the claimant in EPO-2026-0002 sees (party view):")
    for entry in party_view(rt.audit.events("EPO-2026-0002")):
        print(f"  {entry['who']}: {entry['what']}")
    print("\nInspect any case with: gca --state", state, "audit <case-id> [--party-view]")
    return 0


async def _eval(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="gca-eval-") as scratch:
        report = await evaluate_completeness(Path(scratch), provider=args.model)
    print(f"Completeness evaluation, model {report.model}, {len(report.results)} labelled filings\n")
    print(f"{'Case':<15} {'Expected':<15} {'Predicted':<16} {'Expected codes':<16} Predicted codes")
    for r in report.results:
        print(f"{r.case_id:<15} {r.expected_status:<15} {r.predicted_status:<16} "
              f"{','.join(r.expected_codes) or '-':<16} {','.join(r.predicted_codes) or '-'}")
        if r.note:
            print(f"{'':<15} passed to a human: {r.note}")
    print(f"\nRecall {report.recall:.2f} (target >= {TARGETS['recall']}), precision {report.precision:.2f}, "
          f"false 'complete' {report.false_complete_rate:.0%} (target <= {TARGETS['false_complete_rate']:.0%}), "
          f"status accuracy {report.status_accuracy:.0%}")
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    print("Targets met." if report.meets_targets else "Targets NOT met.")
    return 0 if report.meets_targets else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gca", description="Governed Case Agents: walking skeleton CLI")
    parser.add_argument("--state", default=".gca",
                        help="directory for local case records, audit trails and checkpoints")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="lodge a filing and run its matter until it finishes or waits at a gate")
    run.add_argument("filing", help=f"path to a Form A JSON file, e.g. {default_pack_dir().name}/data/filings/...")
    run.add_argument("--mode", choices=[m.value for m in Mode], help="override the agent's autonomy mode")
    run.add_argument("--model", choices=PROVIDERS, default="scripted")

    dec = sub.add_parser("decide", help="give a human decision at a waiting gate and resume the matter")
    dec.add_argument("case_id")
    choice = dec.add_mutually_exclusive_group(required=True)
    choice.add_argument("--approve", action="store_true")
    choice.add_argument("--reject", action="store_true")
    choice.add_argument("--amend", metavar="CODES", help="approve with these codes instead, e.g. D01,D05")
    dec.add_argument("--by", required=True, help="identifier of the official deciding")
    dec.add_argument("--role", default="registrar")

    aud = sub.add_parser("audit", help="verify a case's audit chain and print it, or the party view")
    aud.add_argument("case_id")
    aud.add_argument("--party-view", action="store_true")

    sub.add_parser("demo", help="run every seed filing end to end with the scripted model")

    ev = sub.add_parser("eval", help="evaluate completeness checking against the labelled seed filings")
    ev.add_argument("--model", choices=PROVIDERS, default="scripted")
    ev.add_argument("--json", metavar="PATH", help="also write the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    commands = {"run": _run, "decide": _decide, "demo": _demo, "eval": _eval}
    if args.command == "audit":
        return _audit(args)
    return asyncio.run(commands[args.command](args))


if __name__ == "__main__":
    raise SystemExit(main())
