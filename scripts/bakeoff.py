"""Run the model bake-off (ADR-008) on DL-14, and summarise it: completeness, the other agents, and translation.

    . .\\live.local.ps1
    .\\.venv\\Scripts\\python.exe scripts\\bakeoff.py gpt-6-astra gpt-6.1-sol Mistral-Large-3 gpt-oss-120b

Every candidate is a deployment on the same AI Services resource. The critic (GCA_CRITIC_MODEL) and the decision
model stay fixed, so only the candidate changes. Candidates run in parallel, since each deployment has its own quota;
each candidate's evaluations run one after another, at a modest concurrency, so throttling does not bias them. JSON
reports and logs go to evals/results/bakeoff-<date>/, and report.md summarises them. --report-only rebuilds report.md
from the JSON already there.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GCA = Path(sys.executable).with_name("gca.exe" if os.name == "nt" else "gca")


def chain(name: str, commands: list[list[str]], out: Path, codes: dict[str, int]) -> None:
    for command in commands:
        label = f"{command[1]}-{name}"
        with (out / f"{label}.log").open("w", encoding="utf-8") as log:
            codes[label] = subprocess.call([str(GCA), *command[1:]], stdout=log, stderr=subprocess.STDOUT, cwd=ROOT,
                                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        print(f"{label}: exit {codes[label]}", flush=True)


def run(candidates: list[str], out: Path, agents: int, translations: int) -> None:
    codes: dict[str, int] = {}
    threads = []
    for model in candidates:
        commands = [
            ["gca", "eval", "--model", "azure_openai", "--dataset", "dl14", "--deployment", model, "--concurrency",
             "3", "--json", str(out / f"completeness-{model}.json")],
            ["gca", "eval-agents", "--model", "azure_openai", "--deployment", model, "--limit", str(agents),
             "--concurrency", "3", "--json", str(out / f"agents-{model}.json")],
            ["gca", "eval-translation", "--engine", f"model:{model}", "--limit", str(translations), "--concurrency",
             "3", "--json", str(out / f"translation-{model}.json")],
        ]
        threads.append(threading.Thread(target=chain, args=(model, commands, out, codes)))
    threads.append(threading.Thread(target=chain, args=("azure-translator", [
        ["gca", "eval-translation", "--engine", "azure", "--limit", str(translations), "--json",
         str(out / "translation-azure-translator.json")]], out, codes)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def percent(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} s"


def euros(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"€{value:.{digits}f}"


def load(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def report(candidates: list[str], out: Path) -> str:
    lines = [f"# Model bake-off on DL-14, {out.name.removeprefix('bakeoff-')}", "",
             "Each candidate is a deployment on the same Azure AI Services resource (Sweden Central, Global Standard). "
             "The critic (grok-4.7) and the decision model (Microsoft-Decision-1) stay fixed. Costs use the assumed "
             "price of €3 per million tokens for every model, so they compare token use, not list prices [verify].",
             "", "## Filing Completeness agent (200 filings)", "",
             "| Model | Recall | Precision | False 'complete' | Status accuracy | Free-text checks proposed | "
             "P95 a filing | Cost per 1,000 | Targets |", "|---|---|---|---|---|---|---|---|---|"]
    for model in candidates:
        r = load(out / f"completeness-{model}.json")
        if r is None:
            lines.append(f"| {model} | not run | | | | | | | |")
            continue
        lines.append(f"| {model} | {r['recall']:.2f} | {r['precision']:.2f} | {percent(r['false_complete_rate'])} | "
                     f"{percent(r['status_accuracy'])} | {percent(r['check_recall'])} | {seconds(r['p95_seconds'])} | "
                     f"{euros(r['cost_per_1000_eur'])} | {'met' if r['meets_targets'] else 'missed'} |")
    lines += ["", "## Allocation, Order Drafting and Scheduling agents (complete filings)", "",
              "| Model | Allocation explanations correct | Drafts | Golden facts covered | Consistent | "
              "Citations valid | "
              "Template | First draft passed | Scheduling proposals correct | P95 drafting | Drafting cost a case |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for model in candidates:
        r = load(out / f"agents-{model}.json")
        if r is None:
            lines.append(f"| {model} | not run | | | | | | | | | |")
            continue
        a, d, s = r["summary"]["allocation"], r["summary"]["drafting"], r["summary"]["scheduling"]
        lines.append(f"| {model} | {percent(a['correct'])} | {d['drafted']}/{d['cases']} | {percent(d['coverage'])} | "
                     f"{percent(d['consistency'])} | {percent(d['citation_validity'])} | "
                     f"{percent(d['template_conformance'])} | {percent(d['first_draft_passed'])} | "
                     f"{percent(s['correct'])} | {seconds(d['p95_seconds'])} | {euros(d['eur_per_case'], 4)} |")
    lines += ["", "## Translation engines (working copies into Lithuanian)", "",
              "| Engine | Filings | Glossary terms used | Working copies withheld | Engine failures | P95 a filing |",
              "|---|---|---|---|---|---|"]
    for name in ["azure-translator", *candidates]:
        r = load(out / f"translation-{name}.json")
        if r is None:
            continue
        s = r["summary"]
        lines.append(f"| {r['engine']} | {s['texts']} | {percent(s['glossary_accuracy'])} of {s['glossary_terms']} | "
                     f"{s['blocked']} | {s['errors']} | {seconds(s['p95_seconds'])} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("candidates", nargs="+", help="deployment names on the AI Services resource")
    parser.add_argument("--agents", type=int, default=20, help="complete filings for the agents' evaluation")
    parser.add_argument("--translations", type=int, default=60, help="filings for the translation engines")
    parser.add_argument("--out", type=Path, default=ROOT / "evals" / "results" / f"bakeoff-{date.today().isoformat()}")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if not args.report_only:
        run(args.candidates, args.out, args.agents, args.translations)
    (args.out / "report.md").write_text(report(args.candidates, args.out), encoding="utf-8")
    print(f"Report: {args.out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
