"""Compare model deployments and their drafting critics on the same synthetic payment orders (ADR-008).

    .\\.venv\\Scripts\\python.exe scripts\\bakeoff.py --concurrency 2 --probe-critics `
        gpt-6.1-sol:Mistral-Large-3 mistral-large-4-latest:gpt-6.3-astra gpt-6.3-astra:mistral-large-4-latest

Use one AI Services resource and decision deployment. A bare deployment keeps GCA_CRITIC_MODEL, or reviews
its own drafts if unset. A lead:critic pair overrides the critic only in that lead's subprocesses.
Use a fresh output directory for each run. --report-only reads existing JSON without calling Azure.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from itertools import groupby
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GCA = Path(sys.executable).with_name("gca.exe" if os.name == "nt" else "gca")


def run(pairs: dict[str, str], out: Path, agents: int, translations: int, concurrency: int, probe: bool) -> bool:
    def evaluate(model: str, command: str, result: str, *options: str) -> bool:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "GCA_AZURE_OPENAI_MODEL": model}
        if pairs[model]:
            env["GCA_CRITIC_MODEL"] = pairs[model]
        path = out / f"{result}.json"
        log_path = out / f"{result}.log"
        args = [str(GCA), command, *options, "--concurrency", str(concurrency), "--json", str(path)]
        with log_path.open("w", encoding="utf-8") as log:
            code = subprocess.call(args, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT, env=env)
        print(f"{result}: exit {code}", flush=True)
        # A missed filing target still supplies evidence. A broken run must not look like a model score.
        if code == 1 and command == "eval":
            scores = load(path)
            if scores is not None and scores["meets_targets"] is False:
                return False
        if code or not path.exists():
            raise RuntimeError(f"{result} failed (exit {code}); see {log_path}")
        return True

    live = ("--model", "azure_openai")
    with ThreadPoolExecutor(max_workers=len(pairs) + 1) as pool:
        translator = pool.submit(evaluate, next(iter(pairs)), "eval-translation", "translation-azure-translator",
                                 "--engine", "azure", "--limit", str(translations))
        filings = [pool.submit(evaluate, model, "eval", f"completeness-{model}", *live,
                               "--dataset", "dl14", "--deployment", model) for model in pairs]
        passed = [job.result() for job in filings]
        translator.result()

        # Reversed pairs use both deployments. Do not run them against each other's quota.
        for model in pairs:
            evaluate(model, "eval-agents", f"agents-{model}", *live, "--deployment", model, "--limit", str(agents))
        if probe:
            reviewers = {critic or model: model for model, critic in pairs.items()}
            probes = [pool.submit(evaluate, model, "eval-critic", f"critic-{critic}", *live, "--limit", str(agents))
                      for critic, model in reviewers.items()]
            for job in probes:
                job.result()

        copies = [pool.submit(evaluate, model, "eval-translation", f"translation-{model}",
                              "--engine", f"model:{model}", "--limit", str(translations)) for model in pairs]
        for job in copies:
            job.result()
    return all(passed)


def percent(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} s"


def euros(value: float | None, scale: int = 1) -> str:
    return "-" if value is None else f"€{value * scale:.2f}"


def load(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def align_tables(lines: list[str]) -> str:
    result = []
    for table, block in groupby(lines, lambda line: line.startswith("|")):
        if not table:
            result.extend(block)
            continue
        rows = [[cell.strip() for cell in line[1:-1].split("|")] for line in block]
        widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
        rows[1] = ["-" * width for width in widths]
        for row in rows:
            result.append("| " + " | ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)) + " |")
    return "\n".join(result) + "\n"


def report(pairs: dict[str, str], out: Path) -> str:
    lines = ["---", f'title: "Payment order model bake-off: {out.name.removeprefix("bakeoff-")}"',
             "description: Filing, agent, review and translation scores on synthetic payment orders.", "---", "",
             "The filing check measures the lead with the rules and decision service. The critic reviews order "
             "drafts only. Costs use measured usage at the assumed rates in each JSON file, not Azure invoices.",
             "", "## Filing completeness", "",
             "| Lead | Decision service | Filings | Recall | Precision | False 'complete' | Status accuracy | "
             "Free-text checks proposed | P95 a filing | Cost per 1,000 | Targets |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for model in pairs:
        r = load(out / f"completeness-{model}.json")
        if r is None:
            lines.append(f"| {model} | not run | | | | | | | | | |")
            continue
        if r["model"] != f"azure_openai:{model}":
            raise ValueError(f"Wrong lead in completeness-{model}.json")
        lines.append(f"| [{model}](completeness-{model}.json) | {r['decider']} | {len(r['results'])} | "
                     f"{r['recall']:.3f} | {r['precision']:.3f} | {r['false_complete_rate']:.2%} | "
                     f"{percent(r['status_accuracy'])} | {percent(r['check_recall'])} | {seconds(r['p95_seconds'])} | "
                     f"{euros(r['cost_per_1000_eur'])} | {'met' if r['meets_targets'] else 'missed'} |")
    lines += ["", "## Allocation, order drafting and scheduling", "",
              "First-pass counts, fact coverage and consistency include all attempted cases. Citations and templates "
              "use completed drafts. Scheduling counts only reached hearings.", "",
              "| Lead | Critic | Allocation correct | Drafts | First pass | Facts covered | Consistent | "
              "Citations valid | Template | Scheduling correct |", "|---|---|---|---|---|---|---|---|---|---|"]
    critics = []
    timing = []
    for model, expected in pairs.items():
        r = load(out / f"agents-{model}.json")
        if r is None:
            lines.append(f"| {model} | not run | | | | | | | | |")
            continue
        critic = r["critic"].removeprefix("azure_openai:")
        if r["model"] != f"azure_openai:{model}" or (expected and critic != expected):
            raise ValueError(f"Requested pair does not match agents-{model}.json")
        if critic not in critics:
            critics.append(critic)
        a, d, s = r["summary"]["allocation"], r["summary"]["drafting"], r["summary"]["scheduling"]
        first = sum(row["state"] == "OrderDrafted" and row["rounds"] == 1 for row in r["drafting"])
        lines.append(f"| [{model}](agents-{model}.json) | {critic} | {percent(a['correct'])} | "
                     f"{d['drafted']}/{d['cases']} | {first}/{d['cases']} | {percent(d['coverage'])} | "
                     f"{percent(d['consistency'])} | {percent(d['citation_validity'])} | "
                     f"{percent(d['template_conformance'])} | {percent(s['correct'])} of {s['cases']} |")
        timing.append(f"| {model} | {seconds(a['p95_seconds'])} | {seconds(d['p95_seconds'])} | "
                      f"{seconds(s['p95_seconds'])} | {euros(a['eur_per_case'], 1000)} | "
                      f"{euros(d['eur_per_case'], 1000)} | {euros(s['eur_per_case'], 1000)} |")
    lines += ["", "## Time and estimated cost by stage", "",
              "Time is P95. Allocation time starts at lodging, so it overlaps the filing measurement. "
              "Costs cover agent tokens per 1,000 attempts at that stage. Drafting includes review and revisions.", "",
              "| Lead | To allocation | Drafting | Scheduling | Allocation cost | Drafting cost | Scheduling cost |",
              "|---|---|---|---|---|---|---|", *timing]
    probes = []
    for critic in critics:
        r = load(out / f"critic-{critic}.json")
        if r is not None:
            if r["critic"] != f"azure_openai:{critic}":
                raise ValueError(f"Wrong reviewer in critic-{critic}.json")
            f, n = r["flagged"], r["cases"]
            probes.append(f"| [{critic}](critic-{critic}.json) | {f['wrong_due_date']}/{n} | "
                          f"{f['paid_in_full']}/{n} | {f['clean']}/{n} |")
    if probes:
        lines += ["", "## Independent critic checks", "",
                  "Each critic reads the same reference passages and two changes per passage. A flag means a nonempty "
                  "issues list. Inspect the issues before treating a flag on a reference as a false alarm.", "",
                  "| Critic | Wrong due date flagged | False payment flagged | Unchanged passage flagged |",
                  "|---|---|---|---|", *probes]
    lines += ["", "## Translation engines (working copies into Lithuanian)", "",
              "| Engine | Filings | Glossary terms used | Working copies withheld | Engine failures | P95 a filing |",
              "|---|---|---|---|---|---|"]
    for name in ["azure-translator", *pairs]:
        r = load(out / f"translation-{name}.json")
        if r is None:
            lines.append(f"| {name} | not run | | | | |")
            continue
        s = r["summary"]
        terms = sum(score["terms"] for score in r["scores"])
        used = sum(score["terms_used"] for score in r["scores"])
        lines.append(f"| [{r['engine']}](translation-{name}.json) | {s['texts']} | "
                     f"{used}/{terms} ({percent(s['glossary_accuracy'])}) | "
                     f"{s['blocked']} | {s['errors']} | {seconds(s['p95_seconds'])} |")
    return align_tables(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("candidates", nargs="+", metavar="LEAD[:CRITIC]", help="one entry per lead deployment")
    parser.add_argument("--agents", type=int, default=20, help="complete filings for the agents' evaluation")
    parser.add_argument("--translations", type=int, default=60, help="filings for the translation engines")
    parser.add_argument("--concurrency", type=int, default=3, help="simultaneous filings per evaluator")
    parser.add_argument("--probe-critics", action="store_true", help="also review three passages per complete filing")
    parser.add_argument("--out", type=Path, default=ROOT / "evals" / "results" / f"bakeoff-{date.today().isoformat()}")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    pairs: dict[str, str] = {}
    for candidate in args.candidates:
        model, separator, critic = candidate.partition(":")
        if not model or (separator and (not critic or ":" in critic)):
            parser.error("expected LEAD or LEAD:CRITIC")
        if model.casefold() in {name.casefold() for name in pairs}:
            parser.error(f"duplicate lead {model}: use a separate output directory for another critic")
        pairs[model] = critic
    if min(args.agents, args.translations, args.concurrency) < 1:
        parser.error("sample sizes and concurrency must be positive")
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    passed = True
    if not args.report_only:
        if any(args.out.glob("*.json")):
            parser.error("output already contains results; use --report-only or a fresh --out directory")
        default = os.environ.get("GCA_CRITIC_MODEL", "")
        pairs = {model: critic or default for model, critic in pairs.items()}
        passed = run(pairs, args.out, args.agents, args.translations, args.concurrency, args.probe_critics)
    (args.out / "report.md").write_text(report(pairs, args.out), encoding="utf-8")
    print(f"Report: {args.out / 'report.md'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
