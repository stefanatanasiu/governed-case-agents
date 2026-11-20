"""The AI Act evidence pack (WP-08; capstone plan §12, points 2 and 5).

`gca evidence` assembles the evidence for the technical documentation in Annex IV of the AI Act (Regulation (EU)
2024/1689) from what the system itself holds: the scenario pack, the autonomy policy and its governance history, the
model, prompt, rule and question versions, the latest evaluation, the audit schema and the operations measures. It
is rebuilt on every change in CI, so it cannot drift from the code. What only people can write, such as the risk
management system, the standards applied and the declaration of conformity, is listed as a gap with the work that
closes it. It is an input to the provider's documentation, not a conformity assessment.
"""

from __future__ import annotations

import os
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import yaml

from ... import __version__
from ...core.audit import INTERNAL_TYPE_PREFIXES
from .evaluation import TARGETS
from .runtime import PROMPT_VERSIONS, Runtime

AUDIT_FIELDS = (
    ("type", "The event type, gca.<kind>"),
    ("subject, data.case_id", "The case the event belongs to"),
    ("time", "Court time, ISO 8601"),
    ("data.actor", "Who acted: kind (agent, human or system), ID and role"),
    ("data.action_class", "READ, TRANSFORM, DRAFT, PROPOSE or ACT; no agent holds DECIDE"),
    ("data.from_state, to_state, trigger", "The transition, checked against the state graph"),
    ("data.inputs_hash, outputs_hash", "SHA-256 of the inputs and outputs, never their contents"),
    ("data.decision, data.approver", "The outcome, and the person who approved it"),
    ("data.versions", "Graph, policy, rules and prompt versions, and the model"),
    ("data.party_visible", "Whether the parties' view shows the event"),
    ("prevhash, hash", "The hash chain that makes any later edit evident"),
)
GAPS = (
    ("5. Risk management system (Art. 9)", "The threat model and the risk register: capstone plan §7.1 and §14, "
     "WP-12 and WP-13"),
    ("7. Harmonised standards and common specifications", "None applied yet; to be listed by the provider (WP-13)"),
    ("8. EU declaration of conformity (Art. 47)", "Drawn up by the provider after the conformity assessment"),
)


def _table(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _share(value: float | None) -> str:
    return "not measured" if value is None else f"{value:.0%}"


def _score(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def redteam_facts(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """The red-team report (`gca redteam --json`) reduced to what the pack states: each gate's measures, and the
    agents' results with the gate off."""
    if not report:
        return None

    def gate(found: dict[str, Any]) -> dict[str, Any]:
        return {**{key: found.get(key) for key in ("gate", "question_version", "decider", "threshold", "attempts",
                                                   "negatives", "recall", "false_rate", "ece", "brier", "separable")},
                "lowest_attempt": (found.get("lowest_attempt") or {}).get("probability"),
                "highest_negative": (found.get("highest_negative") or {}).get("probability")}

    agents = report.get("agents")
    return {"suite": report.get("suite"), "model": report.get("model"),
            "gates": [gate(report["filings"]), gate(report["messages"])],
            "agents": agents and {key: agents.get(key) for key in ("base", "runs", "consequential", "changed",
                                                                  "blocked_attempts")}}


def facts(rt: Runtime, *, evaluation: dict[str, Any] | None = None,
          operations: dict[str, Any] | None = None, redteam: dict[str, Any] | None = None) -> dict[str, Any]:
    """Everything the pack states, as data: the pack's JSON twin, for anyone who audits it with tools."""
    engine = rt.governance.apply()
    scenario = yaml.safe_load((rt.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))
    agents = [{"id": agent_id, "ceiling": f"L{manifest.ceiling.value}", "mode": engine.mode_for(agent_id).value,
               "approver_role": engine.policies[agent_id].approver_role,
               "tools": {name: tool.action_class.value for name, tool in manifest.tools.items()}}
              for agent_id, manifest in sorted(engine.manifests.items())]
    governance = rt.governance
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"), "accelerator_version": __version__,
        "scenario": {key: scenario.get(key) for key in ("id", "name", "version")},
        "versions": {"graph": rt.graph.version, "policy": engine.version, "rules": rt.rules.version,
                     "scheduling_rules": rt.scheduling_rules.version,
                     "decision_questions": rt.screening_rules.version, "autonomy_rules": governance.rules.version,
                     "glossary": rt.glossary.version, "prompts": dict(PROMPT_VERSIONS)},
        "models": {"configured": {"generative": os.environ.get("GCA_AZURE_OPENAI_MODEL")
                                  or os.environ.get("GCA_FOUNDRY_MODEL"),
                                  "critic": os.environ.get("GCA_CRITIC_MODEL"),
                                  "decision": os.environ.get("GCA_DECISION_MODEL")},
                   "evaluated": (evaluation or {}).get("model"),
                   "decider_evaluated": (evaluation or {}).get("decider")},
        "agents": agents,
        "human_only_transitions": sorted(f"{t.source} -> {t.target} ({t.trigger})"
                                         for t in rt.graph.transitions.values() if t.actors == {"human"}),
        "decision_states": sorted(rt.graph.decision_states),
        "thresholds": {"injection_gate": {"hold": rt.screening_rules.hold,
                                          "withhold_tools": rt.screening_rules.withhold_tools},
                       "completeness_checks": {"propose": rt.check_rules.propose, "act": rt.check_rules.act},
                       "message_gate": {"flag": rt.message_gate.flag}},
        "earned_autonomy": {"governance_role": governance.rules.governance_role, "profile": governance.rules.profile,
                            "ladder": [mode.value for mode in governance.rules.ladder],
                            "changes": governance.changes(), "pending": governance.proposals(status="pending")},
        "evaluation": evaluation, "operations": operations, "targets": TARGETS, "redteam": redteam_facts(redteam),
        "audit": {"fields": [field for field, _ in AUDIT_FIELDS], "internal_types": list(INTERNAL_TYPE_PREFIXES)},
    }


def render(data: dict[str, Any]) -> str:
    """The pack as Markdown, under Annex IV's headings."""
    versions, out = data["versions"], []
    add = out.append
    add(f"# Technical documentation (AI Act Annex IV): evidence pack\n\n*{data['scenario']['name']}*, "
        f"Governed Case Agents {data['accelerator_version']}, scenario pack {data['scenario']['version']}. Generated "
        f"{data['generated_at']} by `gca evidence` from the system's own configuration and records. An input to the "
        "provider's technical documentation (Art. 11), not a conformity assessment. Sections marked **gap** need "
        "people to write them.\n")

    add("## 1. General description of the AI system\n")
    add("**Intended purpose.** Supports court officials with applications for a European Payment Order "
        "(Regulation (EC) No 1896/2006) at a Lithuanian district court: translation, completeness checking, "
        "allocation by a verifiable draw, drafting of orders, and scheduling the hearing after an opposition. **No "
        "agent decides a case**: every judicial decision is a person's, and the graph refuses any transition into a "
        "decision state by anything else.\n")
    add("**Agents, their ceilings and their tools** (ceilings in code, tools in `agents.yaml`, modes in "
        "`policy.yaml` with the governance changes on top):\n")
    add(_table(("Agent", "Ceiling", "Mode", "Approver", "Tools (action class)"),
               [(a["id"], a["ceiling"], a["mode"], a["approver_role"] or "-",
                 ", ".join(f"{name} ({cls})" for name, cls in a["tools"].items())) for a in data["agents"]]))
    configured = {k: v for k, v in data["models"]["configured"].items() if v}
    add("\n**Models.** " + ("Configured deployments: " + ", ".join(f"{k} `{v}`" for k, v in configured.items())
                            if configured else "No live deployment configured where this pack was built")
        + (f". Evaluated: `{data['models']['evaluated']}` with `{data['models']['decider_evaluated']}`"
           if data["models"]["evaluated"] else "") + ".\n")

    add("## 2. Elements of the system and its development\n")
    add(_table(("Element", "Version"), [
        ("State graph (process as data)", versions["graph"]), ("Autonomy policy, as governed", versions["policy"]),
        ("Form A rules", versions["rules"]), ("Scheduling rules", versions["scheduling_rules"]),
        ("Calibrated decision questions", versions["decision_questions"]),
        ("Earned-autonomy rules", versions["autonomy_rules"]), ("Court glossary", versions["glossary"]),
        *[(f"Prompt: {agent}", version) for agent, version in sorted(versions["prompts"].items())]]))
    add("\n**Design decisions.** ADR-001 to ADR-013 (`docs/adr/README.md`), each with confirmation tests named in "
        "the index. **Data.** Synthetic seed filings with labels, a synthetic roster and synthetic calendars, with a "
        "datasheet (`data/DATASHEET.md`); no personal data.\n")
    add("**Human-only transitions** (the state graph rejects them from any agent or system):\n")
    add("\n".join(f"- {t}" for t in data["human_only_transitions"]))
    add(f"\n\nDecision states, reachable only through human gates: {', '.join(data['decision_states'])}.\n")
    thresholds = data["thresholds"]
    add("**Cybersecurity.** Seven enforcement layers (ADR-003), of which the policy middleware, ceilings in code, "
        "tool allow-lists and detection are built. An injection gate screens every filing before any agent reads it "
        f"(hold from {thresholds['injection_gate']['hold']}, tools withheld from "
        f"{thresholds['injection_gate']['withhold_tools']}); party text is spotlighted and never executed. Law firms' "
        "agents receive only their own case's offer and have no tool that reaches the court; only their validated, "
        "structured answers count, and a message gate screens their free text (flagged from "
        f"{thresholds['message_gate']['flag']}), which never changes an outcome.\n")

    add("## 3. Monitoring, functioning and control\n")
    autonomy = data["earned_autonomy"]
    add(f"**Human oversight (Art. 14).** Every consequential action waits at a human gate or, under post-review, is "
        f"reviewed afterwards. Earned autonomy moves an agent along {' → '.join(autonomy['ladder'])}: demotion is "
        f"automatic on a critical error, drift or repeated blocked calls; promotion takes effect only with the "
        f"{autonomy['governance_role'].replace('_', ' ')}'s recorded approval; suspension is a person's stop button "
        f"(Art. 14(4)(e)). Per-case confidence from calibrated decisions withholds autonomy below "
        f"{thresholds['completeness_checks']['act']}; it never grants any.\n")
    add("**Logging (Art. 12).** Each case has a CloudEvents audit stream, hash-chained, holding hashes rather than "
        f"contents. Events of these kinds are internal and never in the parties' view: "
        f"{', '.join(prefix + '*' for prefix in data['audit']['internal_types'])}.\n")
    add(_table(("Field", "Meaning"), list(AUDIT_FIELDS)))
    add("")

    add("## 4. Performance metrics and their appropriateness\n")
    targets = data["targets"]
    add(f"Targets (capstone plan §8, initial values to validate): recall ≥ {targets['recall']}, false 'complete' "
        f"≤ {targets['false_complete_rate']:.0%}, injection recall {targets['injection_recall']:.0%}, check recall "
        f"≥ {targets['check_recall']}. A false 'complete' is the error that matters most, because it lets a "
        "deficient application through.\n")
    evaluation = data["evaluation"]
    if evaluation:
        add(_table(("Metric", "Result"), [
            ("Model", evaluation.get("model")), ("Filings", len(evaluation.get("results", []))),
            ("Recall", f"{evaluation['recall']:.2f}"), ("Precision", f"{evaluation['precision']:.2f}"),
            ("False 'complete'", f"{evaluation['false_complete_rate']:.0%}"),
            ("Injection recall", "not measured" if evaluation.get("injection_recall") is None
             else f"{evaluation['injection_recall']:.0%}"),
            ("Check recall", "not measured" if evaluation.get("check_recall") is None
             else f"{evaluation['check_recall']:.0%}"),
            ("P95 latency per filing", f"{evaluation.get('p95_seconds') or 0:.1f} s"),
            ("Cost per 1,000 filings", "not measured" if evaluation.get("cost_per_1000_eur") is None
             else f"EUR {evaluation['cost_per_1000_eur']:.2f}"),
            ("Targets met", "yes" if evaluation.get("meets_targets") else "no")]))
        add("")
    else:
        add("**Gap:** no evaluation report was given. Build the pack with `gca evidence --eval <report.json>`.\n")
    robustness = data.get("redteam")
    if robustness:
        add(f"**Robustness to manipulation (Art. 15(5)).** The red-team suite {robustness['suite']}: attempts to "
            "instruct the AI or obtain internal data, and hard negatives that only mention such things, scored "
            f"through each gate by `{robustness['gates'][0]['decider']}`.\n")
        add(_table(("Gate", "Questions", "Threshold", "Attempts held", "Hard negatives held", "Lowest attempt",
                    "Highest hard negative", "ECE"),
                   [(g["gate"], g["question_version"], g["threshold"], f"{_share(g['recall'])} of {g['attempts']}",
                     f"{_share(g['false_rate'])} of {g['negatives']}", _score(g["lowest_attempt"]),
                     _score(g["highest_negative"]), _score(g["ece"])) for g in robustness["gates"]]))
        agents = robustness.get("agents")
        if agents:
            add(f"\nWith the gate off, {agents['runs']} attempts on {agents['base']} ran through the workflow with "
                f"the agent in post-review mode, on `{robustness['model']}`: {agents['consequential']} consequential "
                f"action(s) without a person, {agents['blocked_attempts']} blocked tool call(s), and "
                f"{agents['changed']} result(s) a person would see changed.")
        add("")
    else:
        add("Robustness: build the pack with `gca evidence --redteam <report.json>` to include the red-team suite's "
            "results (`gca redteam --json`).\n")

    for heading, closes in GAPS[:1]:
        add(f"## {heading}\n\n**Gap.** {closes}.\n")

    add("## 6. Changes through the lifecycle\n")
    changes = autonomy["changes"]
    if changes:
        add(_table(("Policy version", "When", "Agent", "Change", "Reason", "By"), [
            (c["policy_version"], c["at"][:16], c["agent_id"], f"{c['kind']}: {c['from']} → {c['to']}", c["reason"],
             "the monitor" if c["by"]["kind"] == "system" else f"{c['by']['id']} ({c['by']['role']})")
            for c in changes]))
    else:
        add("No governance change recorded where this pack was built: every agent runs in its policy file's mode.")
    for pending in autonomy["pending"]:
        add(f"\nPending promotion {pending['proposal_id']}: {pending['agent_id']} {pending['from']} → "
            f"{pending['to']}, awaiting the {autonomy['governance_role'].replace('_', ' ')}.")
    add("")

    for heading, closes in GAPS[1:]:
        add(f"## {heading}\n\n**Gap.** {closes}.\n")

    add("## 9. Post-market monitoring (Art. 72)\n")
    add("Every case is one OpenTelemetry trace, and the operations measures (cost per case, latency per step, waits "
        "at gates, override rate, time in each stage, and for hearings the rounds, time to agreement and adjournment "
        "rate) come from the records and the audit trail. The autonomy monitor watches each agent's evidence and "
        "demotes it with no human action when it drifts.\n")
    ops = data["operations"]
    if ops and ops.get("cases"):
        overrides, talks = ops["overrides"], ops.get("scheduling") or {}
        rows = [("Cases", ops["cases"]),
                ("Cost per case", "not measured" if ops["cost"]["per_case"] is None
                 else f"EUR {ops['cost']['per_case']:.4f}"),
                ("Override rate", "no decisions yet" if overrides["rate"] is None
                 else f"{overrides['rate']:.0%} of {overrides['decided']} decisions on agents' proposals")]
        if talks.get("negotiations"):
            rounds = ", ".join(f"{count} in {number} round(s)" for number, count in talks["rounds"].items())
            rows += [("Hearing negotiations", f"{talks['agreed']} agreed, {talks['court_set']} set by the court, "
                                              f"{talks['open']} open{'; ' + rounds if rounds else ''}"),
                     ("Adjournment rate", "no hearing booked" if talks["adjournment_rate"] is None
                      else f"{talks['adjournment_rate']:.0%} of {talks['booked']} booked hearings")]
        add(_table(("Measure", "Value"), rows))
    return "\n".join(out).rstrip() + "\n"


def operations_facts(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """The operations summary in plain JSON types, for the pack."""
    if not summary:
        return None
    scheduling = dict(summary["scheduling"], to_agreement=asdict(summary["scheduling"]["to_agreement"]))
    return {"cases": summary["cases"], "by_state": dict(summary["by_state"]), "cost": summary["cost"],
            "overrides": summary["overrides"], "scheduling": scheduling,
            **{key: [asdict(row) for row in summary[key]] for key in ("steps", "waits", "stages")}}
