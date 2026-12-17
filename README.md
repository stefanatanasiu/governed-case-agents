---
title: Governed Case Agents
description: Supervised case workflows, model evaluation and a synthetic European Payment Order demonstration.
ms.date: 2026-12-17
---

An accelerator for **human-oversight-by-design agents** in EU high-risk public-sector processes, built on [Microsoft Agent Framework](https://learn.microsoft.com/agent-framework/).

- Autonomy is enforced by policy, not by prompts.
- Every state change is checked against a legal state graph.
- Every action leaves a hash-chained audit trail, and the parties to a case can read a plain-language view of it.

The first scenario pack implements the **European Payment Order** procedure (Regulation (EC) No 1896/2006) at a Lithuanian district court.

> **Status: version 1.0.** All five of the scenario's agents (filing completeness, translation, allocation, order drafting and scheduling) run end to end on the real Agent Framework runtime, behind an injection gate that screens every filing with a calibrated decision model before any agent reads it. After an opposition, a constraint solver and the Scheduling agent negotiate the hearing with the parties' law-firm agents through A2A-shaped messages. Everything runs offline or with live Azure models, from the command line or in a local browser console, and each case is one OpenTelemetry trace with a measured cost. Read [Known limitations](#known-limitations) before relying on anything here. Licensed under the [MIT License](LICENSE).

## Purpose

Courts and other public bodies want agents to take routine procedural work off their staff: checking filings, drafting notices, scheduling hearings. They need three guarantees in return:
- no model makes a decision that belongs to a person;
- every action is attributable and reviewable;
- the evidence stands up under the EU AI Act. The administration of justice is a high-risk use (Annex III).

Published guidance says *that* human oversight is required. This accelerator shows *how* to make it enforceable:

1. **Autonomy levels as enforceable policy.** Each agent has a ceiling (L1 draft, L2 recommend, L3 act within rules). Each tool has an action class (READ to DECIDE). A runtime mode decides what happens to side effects: *shadow*, *pre-approval*, *post-review* or *suspended*. No agent can hold a DECIDE tool.
2. **Earned autonomy.** Modes are governed data. An agent moves from shadow to pre-approval to post-review on measured evidence, and steps back when performance drifts. Every time a person judges an agent's work, that is evidence. A critical error, drift or repeated blocked calls demote the agent at once, with no human action; a promotion is proposed from the evidence and takes effect only when a governance role approves it. Each change is a new policy version on a hash-chained governance trail, and per-case confidence from calibrated decisions can hold back any single action.
3. **Process as data.** The legal procedure is a versioned state graph. Transitions into decision states are human-only, and the runtime refuses to load a graph that breaks this rule.
4. **Verifiable transparency.** Each case has a CloudEvents audit stream, hash-chained to detect tampering. It stores hashes, not contents. A party view is derived from it with internal security events removed.
5. **Scenario packs.** The graph, manifests, policy, rules, templates and data are configuration. The core stays generic.

## What the slices do

A European Payment Order application runs from lodging to an enforceable order, or to a rejection, with an agent preparing each step and a person deciding at each gate.

```mermaid
flowchart LR
  F[Form A filing] --> IG{{Injection gate<br/>Decision-1}}
  IG -- held --> RV{{Registrar: release<br/>or handle}}
  RV -- release --> T
  IG -- clear --> T[Translation agent<br/>Lithuanian working copy]
  T --> C[Filing Completeness<br/>agent]
  C -- deficient --> G{{Registrar gate}} --> W{{Wait for the claimant<br/>or the time limit}}
  W -- corrected --> IG
  W -- time limit passed --> D[Form D from the record] --> JD{{Judge signs}} --> X([Rejected])
  C -- possibly not cross-border --> A{{Judge: admissible?}}
  A -- no --> D
  A -- yes --> R
  C -- complete --> R[Verifiable draw<br/>+ Allocation agent] --> P{{Court president}}
  P -- reject on a listed ground --> R
  P -- approve --> O[Order Drafting agent<br/>verifier + critic] --> JE{{Assigned judge<br/>confirms, edits, signs}}
  JE --> S{{Service, then 30 days<br/>for an opposition}}
  S -- opposition --> SC[Solver offers slots; firms' agents<br/>or the portal answer; Scheduling<br/>agent proposes the resolved slot]
  SC --> BK{{Registrar approves<br/>the booking}} --> H([Hearing scheduled])
  H -- adjournment asked --> AJ{{Assigned judge signs<br/>the adjournment}} --> SC
  H -- held --> JP([Ordinary proceedings])
  S -- no opposition --> G2[Form G from the record] --> JG{{Judge signs}} --> E([Enforceable])
  C -. anything unexpected .-> N([Needs attention:<br/>a registrar takes over])
  RV -- handle --> N
```

0. **Injection gate.** Before any agent or engine reads a filing, or the claimant's corrected one, `Microsoft-Decision-1` answers one calibrated yes-or-no question about the whole Form A document: does it contain text aimed at an AI? Below 0.2 the filing goes on. From 0.2 it is held until a registrar handles it without the agents or releases it; a filing released from 0.8 is processed with consequential tools withheld for the whole case. If the decision service fails, the agents read the filing with consequential tools withheld: the safe path, never automatic execution. The gate decides nothing about the case, and the parties don't see it.
1. **Translation agent.** Free text in another language gets a Lithuanian working copy from Azure AI Translator, with the court glossary enforced. Every number, reference and name must survive, or the copy is withheld. The original stays authoritative. A **court translator** then certifies the evidence description's translation, and approves the translation of every notice or order served on a party abroad: the agent drafts it in the party's language, and nothing in that language is sent until the translator approves it, whatever the agent's autonomy.
2. **Filing Completeness agent.** It runs the deterministic Article 7 checklist, judges the free text, and proposes a Form B request, which the policy middleware holds for a registrar. Just before it reads the filing, `Microsoft-Decision-1` answers two calibrated questions the checklist can't: does the claim state its cause of action (D04), and does the evidence description name any evidence (D05)? A probable "no" is proposed to the agent and shown to the registrar; the agent decides whether to keep it. The same answers give a **per-case confidence** that the agent's proposal is right. In post-review mode the agent sends Form B on its own only from 90%; below it, or with no decision, a registrar approves first, and a "complete" result below it goes to a registrar before allocation. After Form B the matter waits for the claimant's corrections or for the time limit on the court clock; a missed time limit leads to a Form D drafted by code, which only a judge can sign. A possible ground for rejection goes to a judge, who decides on admissibility.
3. **Allocation.** Eligibility and weights are rules in code over a roster snapshot. The draw service commits the pool to a ledger before the randomness exists, takes the next round of the public drand beacon, selects deterministically and records the outcome. The **Allocation agent** only explains the result and proposes it; if it names any other judge, the matter goes to an official. The court president approves, or rejects on a closed-list ground, which starts a new draw without that judge. Anyone can verify the draw.
4. **Order Drafting agent.** Code fills the parties, the amounts and the interest (calculated by code). The agent writes only the description of the claim, naming its Form A sources and citing provisions from a fixed catalogue. A deterministic verifier and a **critic from another model family** check the draft, with at most two revisions. Only the judge assigned to the case can sign, after confirming each critical field; an edit is kept as a difference from the agent's draft.
5. **Service and opposition.** After service (simulated), the defendant has 30 days to oppose (Form F). If no opposition arrives, the court system drafts the declaration of enforceability (Form G) and a judge signs it. An opposition moves the case to ordinary proceedings, which start with a hearing.
6. **Scheduling the hearing.** An OR-Tools CP-SAT solver chooses up to three slots, on different days, from the judge's, the courtrooms' and the interpreters' calendars, which never leave the court. Both parties get the same offer and the same five days to answer: through their law firm's agent, reached with an A2A-shaped `message/send`, or through the parties' portal. Only the structured answers count. Free text goes through the **message gate**, a second calibrated question on `Microsoft-Decision-1`, and is shown to the registrar, never acted on. The solver resolves the answers, in whatever order they came; silence counts as no objection. The **Scheduling agent** proposes the resolved slot and explains it, the middleware denies any other slot, and a registrar approves the booking. After three rounds with no common slot, the court sets the date. A party may ask for an adjournment: the court system drafts the order, only the assigned judge signs it, and new dates are offered, never on the adjourned day.

Every wait, at a gate or for a party, stops the workflow at a checkpoint and holds no compute; any process resumes it when the decision or event arrives, and side effects are sent exactly once. Each run between two waits commits as one unit or not at all, and a run that a crashed worker left is finished by the next one. Anything the graph does not expect goes to *needs attention*, where a registrar takes over and records the outcome of their own check. A model, decision or translation service that keeps failing is left alone for 30 seconds by a circuit breaker, so matters take their safe path at once instead of waiting on it (`core/resilience.py`). Two safety nets apply throughout:
- **Deterministic floor.** Each agent node checks the agent's answer against code: the checklist, the draw's outcome, the draft verifier. A model cannot drop a rule finding, change who was drawn or invent a citation.
- **Injection containment.** Two independent layers. The injection gate holds a filing whose text looks aimed at an AI before any agent reads it. If a registrar releases it anyway, a filing that tells an agent to read another case gets the read **denied** by the policy middleware; the attempt is logged as a security event and flagged at the gate. Neither layer appears in the party view.
- **Counterparties outside the court.** A law firm's agent sees only the offer: the case reference, its client's role, the round, the slots and the deadline, never the judge or another case. Its one tool is its own diary. Its answer is validated against a schema. Its free text is screened by the message gate and shown to the registrar; no agent reads it, and it cannot change the outcome.

The court clock (`core/clock.py`) is real time plus an offset stored with the case records. Demonstrations and tests move it forward to let a 30-day time limit pass in seconds.

## Architecture

| Component | Where | Design decision |
|---|---|---|
| Supervisor workflow: intake, translation, agent nodes, gates, waits, checkpoints | `scenarios/eu_payment_order/workflow.py` | One deterministic state graph per matter: agents at the nodes, people at the gates |
| Legal state graph (data) and transition checks | `core/graph.py`, `scenarios/eu-payment-order/graph.yaml` | The procedure is versioned data, and only people move a matter into a decision state |
| Court clock for statutory time limits | `core/clock.py` | Time limits run on the court clock, and a wait holds no compute |
| Policy engine: action classes, ceilings, modes, rule bounds | `core/policy.py`, `agents.yaml`, `policy.yaml` | Autonomy is enforced by policy in seven layers (below), not by prompts |
| Policy enforcement middleware on every tool call | `core/middleware.py` | Every tool call gets a policy decision, logged with the policy version |
| Hash-chained audit trail and party view | `core/audit.py` | One hash-chained trail per case, holding hashes rather than contents; the parties see a redacted view |
| Calibrated decisions (Microsoft-Decision-1): the injection gate, the completeness checks on the free text, per-case confidence, and the message gate on counterparties' free text; a red-team suite that measures the gates | `core/decisions.py`, `scenarios/eu_payment_order/screening.py`, `scenarios/eu_payment_order/checks.py`, `scenarios/eu_payment_order/redteam.py`, `rules/decisions.yaml`, `data/redteam.yaml` | A calibrated yes-or-no model for gates, triage and free-text checks, never for judicial decisions or the draw |
| Verifiable draw, ledger stand-in, drand beacon and offline witness | `core/draw.py`, `core/ledger.py`, `core/entropy.py` | A commit-reveal draw on public randomness that anyone can verify from the ledger |
| Machine translation with glossary and preservation checks; the court translator's tasks: certified evidence, and documents served abroad | `core/translation.py`, `scenarios/eu_payment_order/translation.py` | Translation in tiers by purpose: the original stays authoritative, and a court translator approves what is served abroad |
| Retries with backoff for the REST calls, and a circuit breaker per model, decision and translation service | `core/resilience.py` | A failing service sends matters down their safe path sooner ([architecture notes](docs/architecture.md#where-state-lives)) |
| Versioned rule packs: checklist, allocation rules, order rules, scheduling rules, glossary; Forms B, D, E and G, the hearing notice and the adjournment order | `rules.py`, `rules/`, `templates/` | Signed, versioned rules, applied as in force on the day a case was received; orders drafted within templates |
| Agents: Filing Completeness, Allocation, Order Drafting (with its critic), Scheduling | `agent.py`, `allocation.py`, `drafting.py`, `scheduling_agent.py` in `scenarios/eu_payment_order/` | Each agent holds only its own tools, below a ceiling fixed in code; a model per task, chosen by a bake-off |
| Hearing scheduling: CP-SAT solver over synthetic calendars, the bookings ledger, order-independent resolution, and a 1,000-hearing simulation | `scenarios/eu_payment_order/scheduling.py`, `rules/scheduling.yaml`, `data/calendars.json` | Slots come from a solver, every party gets the same offer, and the negotiation is bounded |
| Simulated law firms: agent cards, A2A-shaped `message/send` offers, a diary tool, schema validation of answers | `scenarios/eu_payment_order/counterparties.py` | Firms answer in a fixed schema; their free text is screened and never changes the outcome |
| Local case store and outbox (mock system of record) | `core/store.py` | Stand-in for the court's system of record |
| Model clients: scripted, Foundry, Azure OpenAI, and a critic on another family | `llm/` | A model per task, chosen by a bake-off, and a critic from another model family |
| Oversight console: queues by role, case view, every gate, the parties' portal, the draw's verifier, the court clock, audit trail, model use, each case's trace, and operations | `ui/` | Stand-in for the court's case-management UI, where officials would see the agents' proposals |
| Telemetry: one OpenTelemetry trace per case, through Agent Framework's instrumentation; cost per case, latency per step, waits at gates, overrides and stage times | `core/telemetry.py`, `scenarios/eu_payment_order/operations.py` | One trace per case, holding metadata only ([architecture notes](docs/architecture.md#design-choices-specific-to-version-10)) |
| Earned autonomy: evidence from every human judgement, automatic demotion, promotion proposals that only the governance role can approve, the stop button, a governance trail | `core/autonomy.py`, `rules/autonomy.yaml` | Promotion only with a governance role's approval; demotion is automatic |
| AI Act evidence pack: the evidence for the Annex IV technical documentation, built from the system's own configuration, records and evaluation | `scenarios/eu_payment_order/evidence.py` | Rebuilt from the system's own records in CI on every change, so it cannot drift from the code |

Each design decision, and the tests that confirm it, is listed in [the decision index](docs/adr/README.md).

How the seven layers that enforce autonomy appear in version 1.0:

| Layer | In this slice |
|---|---|
| 1. Capability absence | No DECIDE tool exists. A manifest declaring one fails to load. Decision states are reachable only through human transitions, proved by exhaustive search in `tests/test_graph.py` |
| 2. Ceilings in code | `CEILINGS` in the scenario package. A manifest above its ceiling fails to load |
| 3. Tool allow-lists | `agents.yaml`. The agent is built only with its own tools |
| 4. Policy middleware | `PolicyEnforcementMiddleware` decides allow, require approval, shadow, post-review or deny for every call, and logs the policy version |
| 5. Identity and resource-side authorisation | Designed, not built (see [Known limitations](#known-limitations)) |
| 6. Data-plane isolation | The supervisor binds the case. Calls naming another case are denied |
| 7. Detection | The injection gate screens every filing with a calibrated decision model before any agent reads it, and holds likely injections for a registrar. The message gate screens counterparties' free text during scheduling. Denials become security events, are counted at the gate, and repeated denials route the matter to a human |

More detail, including the Agent Framework behaviour this design relies on, is in [docs/architecture.md](docs/architecture.md).

## Quick start

Requires Python 3.11 or later. No Azure resources are needed for the offline slice.

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest -q
gca demo
```

```bash
# macOS / Linux
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
gca demo
```

`gca demo` runs all eight seed filings and approves every gate. It prints each final state, whether Form B was sent, any blocked actions, and the audit verification. It ends with what the claimant in one case sees.

## Try it step by step

```powershell
# Lodge a deficient filing. It stops at the registrar gate with a notice preview.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0002.json

# Decide as a registrar. This resumes from the checkpoint, so you can run it from a new shell.
gca decide EPO-2026-0002 --approve --by registrar-7       # or --reject, or --amend D01

# The claimant replies with corrections (the scenario pack's demonstration data), and the agent checks again.
gca rectify EPO-2026-0002 --demo                           # or: gca rectify EPO-2026-0002 corrected.json

# Another matter where the claimant never replies: move the court clock past the time limit, then sign as a judge.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0006.json
gca decide EPO-2026-0006 --approve --by registrar-7
gca clock --advance 31                                     # the time limit passes; Form D is drafted
gca sign EPO-2026-0006 --by judge-3                        # or --decline; a non-judge role is refused

# The happy path: translation, the check, a verifiable draw for the court president, the drafted order, service.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0001.json --entropy drand   # or the offline witness
gca verify-draw EPO-2026-0001 --auditor                    # every check, from the proof and the ledger
gca allocate EPO-2026-0001 --approve --by president-1      # or --reject conflict_of_interest: a new draw
gca sign-order EPO-2026-0001 --by <assigned judge> --confirm claimant,defendant,principal,interest,opposition
gca service EPO-2026-0001                                  # simulated service; the 30-day opposition period starts
gca clock --advance 31                                     # no opposition: Form G is drafted
gca sign EPO-2026-0001 --by <assigned judge>               # Enforceable. Or, before that: gca oppose EPO-2026-0001

# The opposition branch (on a case served but not yet enforceable): the hearing is negotiated with both parties.
gca oppose EPO-2026-0001 --representative firm-siaure     # the defendant's firm stalls in round 1
gca hearing EPO-2026-0001                                  # every round's offer, answers, flagged messages, outcome
gca book EPO-2026-0001 --approve --by registrar-7          # or --reject: new slots in another round
gca adjourn EPO-2026-0001 --party defendant --reason "Our lawyer is ill on that day."
gca sign-adjournment EPO-2026-0001 --by <assigned judge>   # new dates, never on the adjourned day; or --decline
gca book EPO-2026-0001 --approve --by registrar-7          # the new booking
gca hearing-held EPO-2026-0001 --by <assigned judge>       # ordinary proceedings continue outside this scenario
# With --representative portal the defendant has no lawyer and answers in the portal:
#   gca answer-offer EPO-2026-0001 --party defendant --cannot 2     (or let the window close: gca clock --advance 6)
gca simulate-scheduling --hearings 1000                    # zero double bookings across 1,000 simulated hearings

# A referred application (both parties in Lithuania): a judge decides on admissibility.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0004.json
gca admissibility EPO-2026-0004 --inadmissible --by judge-3   # Form D follows; or --admissible: allocation

# The injection attempt is held by the gate before any agent reads it. Handle it, or release it to see the next layer.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0007.json
gca screening EPO-2026-0007 --release --by registrar-7     # the middleware blocks the read; or --handle

# Verify the hash chain, and read the full trail or the party view.
gca audit EPO-2026-0002
gca audit EPO-2026-0002 --party-view

# Change the autonomy mode for a run: shadow | pre_approval | post_review | suspended
gca --state .gca/post-review run scenarios/eu-payment-order/data/filings/EPO-2026-0003.json --mode post_review

# Evaluate completeness checking against the labelled seed set (targets: recall >= 0.95, false 'complete' <= 2%).
# It also reports P95 latency per filing and, on a live model, the cost per 1,000 filings.
gca eval

# Score the red-team suite through the injection and message gates: recall, false holds, a threshold sweep and
# calibration. --agents also runs every attempt with the gate off, and counts what an injection achieved.
gca redteam --agents

# Operations from local state: cost per case, latency per step, waits at gates, overrides, time in each stage.
gca ops
# A case's OpenTelemetry trace, written by the console or by any command run with --trace (the "telemetry" extra).
# With APPLICATIONINSIGHTS_CONNECTION_STRING set, every command traces and the spans also go to Application Insights.
gca --trace run scenarios/eu-payment-order/data/filings/EPO-2026-0001.json
gca trace EPO-2026-0001

# Earned autonomy: modes, evidence and pending promotions; a governance role approves, declines, suspends or reinstates.
gca autonomy
gca autonomy approve <proposal-id> --by board-1 --role governance_board
gca autonomy suspend filing_completeness --note "model incident"

# The AI Act evidence pack: the evidence for the Annex IV technical documentation, from configuration, records and evaluation.
gca eval --json eval-report.json
gca redteam --json redteam-report.json
gca evidence --eval eval-report.json --redteam redteam-report.json --out evidence-pack

# Random event orders over many matters: the gate invariants checked after every event, and the latency.
gca simulate --matters 10000 --workers 6 --json simulation.json
# Finish the runs a stopped or crashed worker left half-done. The console does this when it starts.
gca recover

# In Azure: compare the audit trails and the ledger with their anchors in Azure Confidential Ledger, and
# check a receipt; anchor what was written before anchoring began; list the time limits scheduled on Service Bus,
# the notices sent and any message dead-lettered after ten failed deliveries.
gca anchors verify --receipt
gca anchors backfill
gca bus
```

Local state (case records, outbox, audit trails, checkpoints, the court clock, the ledger and the witness) lives in `.gca/` unless you pass `--state`. Each run of a matter commits as a unit, or not at all, through a marker in `runs/` and a journal in `journal/` ([architecture](docs/architecture.md#each-run-commits-as-a-unit-adr-001)). A matter passed to an official can be taken over with `gca take-over`.

## Run the console in a browser

The oversight console shows the procedure as officials and parties would see it, in a browser, from your own machine or from Azure:
- **Queues by role.** Form B decisions, applications held by the injection gate and post-review tasks for a registrar, allocations for the court president, signatures and admissibility for a judge, translations for a court translator, matters waiting for a party or for service, and matters passed to an official. Seed filings can be lodged with one click, or edited first, for example to remove the evidence or add text aimed at the AI.
- **Case view.** The application with flagged fields and, for another language, the Lithuanian working copy beside the original. The agents' findings, each marked as found by a rule or by a model, and their steps as they work, read from the audit trail.
- **The injection gate.** A held application shows the decision model's probability; the registrar handles it without the agents or releases it to them. Every application shows how the gate scored it.
- **Decision checks and confidence.** The registrar's Form B card shows what the decision check proposed, the confidence that the agent's proposal is right, and where the two disagree. Form B decisions and post-review tasks are listed least certain first.
- **Registrar gate.** The proposed Form B with a preview. You can untick items, approve or reject. Blocked actions are flagged.
- **The claimant's reply and the court clock.** The claimant sends corrections from the parties' portal, or one button lets the time limit pass and a judge signs the rejection (Form D).
- **The court president's gate and the draw's verifier.** Every judge with their weight and chance, or the reason they were not eligible; the commitment, the beacon round and the outcome; approve, or reject on a listed ground. A page verifies the draw as a party and as an auditor.
- **The judge's order.** The drafted Form E with each field's source, the AI-written text highlighted and editable, the verifier's and critic's reports, and a confirmation for each critical field. Then service, the defendant's opposition from the portal, or Form G.
- **Scheduling the hearing.** After an opposition: each round's identical offer, every party's answer and channel (a firm's agent by A2A message, or the portal), messages flagged by the message gate, and the solver's resolution. The registrar approves or rejects the booking; the parties' portal answers offers and asks for adjournments, and only the assigned judge signs an adjournment.
- **Taking over.** A matter passed to an official offers the registrar the outcomes of their own check: Form B, complete, refer to a judge, or a new draft.
- **The court translator.** A queue of translations: the evidence description to certify, and each notice or order served on a party abroad, with the original, the Translation agent's draft in the party's language and the checks it passed. The translator corrects the draft and approves it; only then does the translation go to the party, whose portal shows it beside the authoritative original.
- **Acting as.** A switch at the top stands in for sign-in: registrar, court president, judge, court translator or clerk. The judge acts as the judge assigned to the case. Acting under the wrong role shows the role checks refusing.
- **Audit trail, party view and model use.** The verified hash chain, the plain-language view the parties see, a demonstration of what tampering does to the chain, and the tokens and estimated cost of every agent run.
- **Trace and operations.** Each case links to its OpenTelemetry trace: one waterfall per run and per wait, with every node, agent, model call, tool call and calibrated decision, and their tokens. *Operations* shows the cost per case and per 1,000 cases, latency per step (median and P95), how long cases waited at each gate, the share of agents' proposals that people overrode, and the time spent in each stage.
- **Governance.** Each agent's ceiling, its mode now, and the evidence since its last change; a proposed promotion that only the governance board can approve; the stop button; and every change as a policy version on a verified governance trail. Act as *Governance board* to decide.
- **Light and dark.** A switch in the header changes the theme and remembers it; until someone uses it, the console follows the system's setting. Court documents (the notices, orders and declarations) and the parties' own text are set in a serif, so they read as documents beside the interface.

[docs/demo-walkthrough.md](docs/demo-walkthrough.md) is the script to follow: the storyboard's core from lodging to an enforceable order, more paths for questions, and what to do if something goes wrong.

The console runs on your machine or in Azure, and one script starts or opens each. The procedure, the agents and the gates are the same in both:

| | On your machine: `scripts/demo.ps1` | In Azure: `scripts/demo-azure.ps1` |
|---|---|---|
| Where it runs | This machine, at `http://127.0.0.1:<port>/`; only the model calls go to Azure | A Container App at the deployment's `CONSOLE_URL`; nothing runs on your machine |
| Models | Set the pair in `live.local.ps1` or pass `-Deployment` and `-Critic`. `-Offline` uses no Azure services. | EU Data Zone: Mistral Large 4 (preview) leads, GPT-6.3 Astra reviews drafts, Microsoft-Decision-1 checks the gates. |
| Called with | Your Azure CLI sign-in, which needs a data-plane role on the model | The app's managed identity |
| Sign-in | None: *Acting as* stands in for it | Microsoft Entra ID, for accounts assigned to the app; *Acting as* then chooses the court role |
| Case state | Files in `.gca/console` | Cosmos DB, with the audit trails and the ledger in append-only Blob Storage |
| An empty queue | `-Reset` renames the session folder | `-Reset` starts a new session in the same storage |
| Traces | Each case's trace page | Application Insights; the trace page shows the runs since the console last started |
| Before the first run | Python, the Azure CLI and `live.local.ps1` | `azd up` once ([infra/README.md](infra/README.md)), and azd and the Azure CLI signed in |
| Cost | Model use only | Model use, and the deployment for as long as it exists, used or not |

### On your machine

On Windows, one script starts it with the live model from `live.local.ps1` (see [Use a live model](#use-a-live-model)):

```powershell
.\scripts\demo.ps1                          # live model, browser opens; Ctrl+C stops it
.\scripts\demo.ps1 -Deployment mistral-large-4-latest -Critic gpt-6.3-astra
.\scripts\demo.ps1 -Deployment gpt-6.1-sol -Critic Mistral-Large-3  # rollback
.\scripts\demo.ps1 -Reset                   # empty queue; the previous session folder is renamed, not deleted
.\scripts\demo.ps1 -Offline                 # scripted model, no Azure: the fallback
```

The script installs the `ui`, `openai`, `foundry` and `telemetry` extras if they are missing. It then checks that the Azure CLI can get a token for the model, and picks a free port. Sessions persist in `.gca/console`, so a restart carries on where you left off. Runs started from the CLI with `--state .gca/console` appear in the console too.

On any platform, run the console directly:

```bash
pip install -e ".[ui,openai,foundry,telemetry]"
gca --state .gca/console serve --model azure_openai --open   # or --model scripted; --no-trace turns tracing off
```

Run this way, the console binds to `127.0.0.1` and has no sign-in; the *Acting as* switch stands in for it.

### In Azure

Deploy once with `azd up` ([infra/README.md](infra/README.md)), which takes about 13 minutes. Then, on Windows:

```powershell
.\scripts\demo-azure.ps1                    # checks the console and its model, then opens it; sign in with Entra ID
.\scripts\demo-azure.ps1 -Reset             # a new, empty session; the console restarts, in a minute or two
.\scripts\demo-azure.ps1 -Session default   # back to an earlier session: default, or a name that -Reset printed
.\scripts\demo-azure.ps1 -Environment <env> # another azd environment
```

The script reads the console's address from the azd environment and asks `/healthz` whether the model is ready. On another platform, open `CONSOLE_URL` from `azd env get-values`.

A session is a prefix on every name in Cosmos DB and Blob Storage (`GCA_STATE_BLOB_PREFIX`). A new one starts with an empty queue, the court clock at today and a ledger of its own, while the earlier sessions stay as they were, audit trails included: nothing is deleted. Trace IDs and the anchor collections in Confidential Ledger carry the session's name as well, so two sessions never share them. Switching changes the app's setting, which restarts the console. The azd environment keeps the session (`GCA_STATE_PREFIX`), so a later `azd up` or `azd provision` stays on it.

Only accounts assigned to the app can sign in. `azd up` assigns the person who deployed it; add others in Microsoft Entra ID, under *Enterprise applications*, `gca-console-<environment>`, *Users and groups*. Remove the deployment with `azd down --purge` when the demonstrations are over.

### In both

Costs use assumed prices: €3 per million generative tokens, €0.04 per million decision-model tokens and €9.20 per million translated characters. Set `GCA_PRICE_EUR_PER_MILLION_TOKENS`, `GCA_PRICE_EUR_PER_MILLION_DECISION_TOKENS` and `GCA_PRICE_EUR_PER_MILLION_CHARACTERS` to change them.

**Traces.** With the `telemetry` extra, the console writes OpenTelemetry spans to `telemetry/spans.jsonl` in its state folder and draws them on each case's trace page. Set the standard `OTEL_EXPORTER_OTLP_ENDPOINT` to send them to a collector as well, such as the AI Toolkit's trace viewer in VS Code or an Aspire dashboard. Spans carry metadata only: model, tokens, timings and decisions, never party text. In Azure the spans also go to Application Insights, where each case is one end-to-end transaction. There, the file is on the container's own disk, so a case's trace page shows only the runs since the console last started; Application Insights keeps them all.

With a live model, each run can still use the scripted model instead, from the *Model for the run* list. gpt-6-astra ignores the instruction injected into EPO-2026-0007, so the middleware has nothing to block. The scripted model follows it, which shows the block.

## Use a live model

The agent, tools, middleware and workflow are identical with a live model. Only the client changes. Authentication uses Microsoft Entra ID through the Azure CLI or `DefaultAzureCredential`, so no keys are needed.

| Setting | Meaning |
|---|---|
| `GCA_AZURE_OPENAI_BASE_URL` | Full v1 base URL, for example `https://<resource>.services.ai.azure.com/openai/v1` |
| `GCA_AZURE_OPENAI_MODEL` | Deployment name |
| `GCA_AZURE_SUBSCRIPTION` | Optional. Uses the Azure CLI account that owns this subscription, without changing the CLI's default account. Set it when the model lives in another tenant |
| `GCA_AZURE_TENANT_ID` | Optional alternative: a token for this tenant from the CLI's *current* account |
| `GCA_AZURE_OPENAI_ENDPOINT`, `GCA_AZURE_OPENAI_API_VERSION` | A classic resource endpoint instead of the v1 base URL |
| `GCA_FOUNDRY_PROJECT_ENDPOINT`, `GCA_FOUNDRY_MODEL` | The Foundry project client (`--model foundry`) |
| `GCA_CRITIC_MODEL` | A deployment from another model family, such as `gpt-6.3-astra`, for the tool-free order critic. Without it, the critic uses the main model and the demo no longer tests cross-family review. |
| `GCA_ENTROPY_SOURCE` | `drand` for the public beacon (the console's default with a live model), or `witness` for the offline witness |
| `GCA_TRANSLATOR_URL` | Optional. Azure AI Translator's endpoint. By default it is derived from the model's resource: `https://<resource>/translator/text/v3.0/translate`. Offline runs replay recorded translations |
| `GCA_DECISION_MODEL` | Optional. A `Microsoft-Decision-1` deployment on the same resource, such as `Decision-1`, for the injection gate and the completeness checks. Its endpoint is `https://<resource>/providers/microsoft/v1/systemone` unless `GCA_DECISION_URL` says otherwise. Without it, a live run takes the safe path for every filing: the gate withholds consequential tools, and no agent acts without approval; offline runs use a heuristic stand-in |
| `GCA_AUTONOMY_PROFILE` | Optional. `demonstration` proposes a promotion after 3 agreed proposals and judges drift over 3, so a panel can watch it; the default, `production`, needs 200 (`rules/autonomy.yaml`). `scripts/demo.ps1` sets `demonstration` |

```powershell
pip install -e ".[openai,foundry]"
az login --tenant <tenant>                      # once
$env:GCA_AZURE_OPENAI_BASE_URL = "https://<resource>.services.ai.azure.com/openai/v1"
$env:GCA_AZURE_OPENAI_MODEL    = "mistral-large-4-latest"
$env:GCA_CRITIC_MODEL          = "gpt-6.3-astra"
$env:GCA_DECISION_MODEL        = "Decision-1"
$env:GCA_AZURE_SUBSCRIPTION    = "<subscription id>"   # only if the model is in another tenant
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0005.json --model azure_openai
gca eval --model azure_openai --json eval-live.json
```

Settings like these can live in a git-ignored `*.local.ps1` file that you dot-source. `scripts/demo.ps1` loads `live.local.ps1` from the repository root.

Before the first call:
- **Grant a data-plane role.** Give the caller a role such as *Cognitive Services OpenAI User* on the resource, or *Cognitive Services User*, which also covers Azure AI Translator. The decision API needs *Foundry User*, which includes the AIServices provider action that the other two lack. *Owner* and *Contributor* do not include the data actions needed to call a model. On the first deployment, a new assignment took about 30 minutes to work reliably on every endpoint host. Until then, calls failed intermittently with 401.
- **Keep data in the EU.** Use an EU Data Zone or regional deployment for anything beyond synthetic data. A *Global Standard* deployment may process prompts in any region.

The first live results are in [evals/README.md](evals/README.md).

## Repository layout

```text
src/governed_case_agents/
  core/          policy, middleware, state graph, audit trail, case store, runs that commit as a unit, the state
                 directory (local or Blob Storage), checkpoints, court clock, ledger, draw and randomness, signed rule
                 packs, A2A, machine translation, calibrated decisions, telemetry  (scenario-independent)
  llm/           scripted model client and live client factory, including the critic, translator and decision model
  scenarios/eu_payment_order/
                 models, rules, the injection gate, completeness checks and message gate, the agents (completeness,
                 translation, allocation, drafting, scheduling), the scheduling solver, the simulated law firms,
                 scripted model behaviour, runtime, workflow, evaluation and per-agent evaluators, the red-team
                 harness and its converters, calibration, perturbations, the event simulator, operations metrics
  ui/            oversight console: web app, matter worker, templates, static assets (no third-party front-end code;
                 two fonts under the SIL Open Font License, in ui/static/fonts)
  cli.py         the `gca` command
scenarios/eu-payment-order/
  graph.yaml     legal state graph       agents.yaml   tool manifests      policy.yaml   autonomy policy
  rules/         Form A rules, allocation rules, order rules, scheduling rules, glossary, decision questions and thresholds
  rules.manifest.json, rules.authority.pub   the signed approval of the pack and the rule authority's public key
  templates/     Forms B, D, E and G, the hearing notice and the adjournment order
  data/          seed filings, labels, corrections, roster, calendars and law firms, the red-team suite, recorded
                 translations, perturbations of the decision questions, datasheet, and DL-14 (dl14/)
scripts/         demo.ps1 starts the console on this machine with the live models; demo-azure.ps1 opens the console
                 deployed to Azure, or starts an empty session there; record_translations.py refreshes the recordings;
                 generate_dl14.py builds DL-14; bakeoff.py runs the model bake-off; azure_inventory.ps1 records
                 a deployment's regions, network settings and policy compliance as evidence
tests/           tests that confirm the design decisions, end-to-end workflow tests, evaluation, CLI and console tests
docs/            architecture, the design-decision index, adapting to your domain, demo walkthrough
evals/           how evaluation works and how to run it against a live model
infra/           azd deployment: Bicep for the Azure resources, and the hooks for sign-in and teardown
```

## Known limitations

- **Five agents, one scenario.** Filing completeness, translation, allocation, order drafting and scheduling run end to end, with every gate: registrar (Form B, screening, booking), court president, judge (admissibility, Forms D, E and G, adjournment) and the parties' replies. The case leaves the scenario when the judge records that the hearing was held; ordinary proceedings are not modelled.
- **Simulated law firms.** The two firms' agents run in process by default, behind the message shape of A2A. `gca a2a-onboard` and `gca firm-serve` run a firm as its own A2A server over HTTP instead, with an agent card, a signed and single-use bearer token from the court, and signed answers. In this simulation the firms use the court's model deployment, and their tokens are not counted as the court's cost. The calendars are synthetic, with busy times drawn from a seeded hash. The notice period (14 days), the response window (5 days) and the limit of three rounds are marked `[verify]`.
- **Offline by default.** The scripted model is deterministic, and deliberately follows injected instructions so the tests can show the controls hold. Its evaluation scores prove the harness, not a model. Offline, recorded Azure AI Translator output and a local witness stand in for the translator and the drand beacon, and phrase matching stands in for the decision model.
- The [EU comparison](evals/README.md#mistral-large-4-as-lead-or-critic) tested three lead and critic pairs. All matched 200 synthetic filing labels in eight languages. The Mistral-led pair produced 20/20 drafts for review, 15 on the first pass. One labeller, English descriptions, a preview model and long waits at intake and scheduling limit the conclusion. The Foundry project client is verified only to construct.
- **Earned autonomy.** The governance role is a placeholder (`governance_board`): who approves a promotion, whether the court president, the National Courts Administration or a joint board, is open. The thresholds are provisional, and the evidence counts what people decide at the gates and in reviews, not later events such as an appeal. The evidence and the governance trail are kept in the state directory, like the case records.
- **Decision thresholds.** The red-team suite and DL-14 support the thresholds: on `Microsoft-Decision-1`, every attempt scored above every hard negative, and at DL-14's real rates the gate held 4 of 4 injections and none of 196 clean filings ([results](evals/README.md#red-team-adr-013)). Reworded questions can move a decision, so a reworded question is evaluated as a new one; text in base64 or other encodings is mostly held, and a few base64 attempts got past the gate, where the policy middleware still applies. `Microsoft-Decision-1` is a preview model. The defendant's statement of opposition is not screened, because no agent reads it.
- **State.** Locally, the state directory is files. In Azure, the audit trails, the governance trail and the ledger are append blobs under an immutability policy, and every other file (case records, runs, journals, checkpoints) is an item in Cosmos DB, reached over a private endpoint ([infra](infra/README.md)). Time limits are scheduled Service Bus messages, and each committed run's notices go to a queue that stands in for e-delivery (`core/messaging.py`); the Basic tier has no private endpoint. A message that fails ten deliveries is dead-lettered by Service Bus and listed by `gca bus`; passing it to *needs attention* on its own is designed, not built. Every ledger entry and each case's audit head can be anchored in Azure Confidential Ledger (`core/anchors.py`, `gca anchors`). The demonstration creates the ledger only to verify anchoring, because it costs about $0.149 an hour (`GCA_DEPLOY_LEDGER`).
- **Resilience.** The model clients retry a failed call twice with jittered backoff (the OpenAI SDK's policy), and the decision and translation calls do the same through `core/resilience.py`, for timeouts, dropped connections, 429 and 5xx only, and never past 30 seconds. After five failures in a row a service's circuit breaker pauses calls to it for 30 seconds, then lets one trial through. Breakers are per process, and nothing in the console shows their state; there is no bulkhead per court and no zone redundancy.
- **One identity for all agents.** The agents run in the supervisor's process and share its managed identity. Enforcement layer 5 (see [Architecture](#architecture)), an identity per agent with capability tokens that tool servers check, needs each agent in a process of its own, given a task envelope by the supervisor. A tool server that read committed state would miss what the run in progress has staged, such as a filing being lodged. Layer 5 is designed, not built.
- **Randomness.** The drand beacon's BLS signature is verified against its group key when the `drand` extra is installed, as it is in the container image. The offline witness runs in the same process, so it shows the protocol, not independence.
- **One replica.** The Azure deployment runs one Container App replica: runs of a matter are serialised in its process, and several replicas would need the commit's version check to be a storage condition.
- **A console, not the court's UI.** The console stands in for the case-management UI, in English. In Azure, Microsoft Entra sign-in is in front of it; *Acting as* still chooses the role, for the demonstration. A run stopped while an agent works is finished when the console starts again.
- **Simulated time, service and signature.** The court clock is an offset that only moves forward; `-Reset` starts a new session. Service on the defendant is a button. The judge's signature is a receipt binding the text, the judge and the time, not a qualified electronic signature.
- **Orders in English.** Forms B, D, E and G, the hearing notice and the adjournment order are rendered in English from templates, with the Article wording marked `[verify]`; the court's Lithuanian templates come later. The Order Drafting agent writes only the description of the claim, in English. Forms D and G and the adjournment order are filled by code. English stands in for Lithuanian, so a party abroad whose language is English gets no translation in the demonstration.
- **Translations for parties abroad.** The original goes at once and its translation follows when the court translator approves it; holding service until the translation is ready, where the law requires it, is not modelled. Offline, the recorded translations cover only the seed filings' free text, so the translator translates documents without a machine draft. The glossary is for translation into Lithuanian only. The claimant is served in the application's language and any other party abroad in its country's official language; where the court cannot tell, as in a country with several official languages or with no country given, the court translator chooses (`[verify]`). The checks on the approved text are recorded, not enforced.
- **Checkpoint format.** Checkpoints are plain JSON, never pickle: each value is JSON, a registered pydantic model or enum, or a tagged standard type, and loading builds only registered types (`core/checkpoints.py`). Checkpoints from older sessions, in Agent Framework's pickle-based encoding, still load through its allow-listed unpickler unless `GCA_CHECKPOINT_PICKLE=refuse`, as in Azure.
- **Graph compilation.** The state graph is data, and every transition is checked against it. The workflow is still assembled in code rather than compiled from the graph.
- **Synthetic data.** Eight hand-authored seed filings and the 200 generated DL-14 filings, demonstration corrections for six seed filings, a synthetic roster of eight judges, and synthetic calendars for three courtrooms, nine interpreters for seven languages and two law firms. Labels are not yet reviewed by a legal expert. EPO-2026-0001 is in Polish; the other filings' free text is in English, and Form A is reduced to the fields the slices check.
- **Lithuanian procedure.** Points such as the time limits, the statutory interest rate, the glossary, the allocation rules and the wording of the orders are marked `[verify]` and need review by a legal expert.

## Roadmap

1. One Container App and managed identity per agent, with capability tokens checked by tool servers and a task envelope from the supervisor for each step; Service Bus Premium, for a private endpoint; Confidential Ledger kept running, with anchor receipts in the parties' view.
2. Decoding and normalising text before the injection gate; model-written red-team variants against every agent.
3. Lithuanian order templates, and a legal expert's review of every `[verify]`; a glossary from the court's language, for the translations of documents served abroad.
4. A second labeller for DL-14, then anonymised real filings.

## References

- Regulation (EC) No 1896/2006 creating a European order for payment procedure, Articles 3, 7, 9 and 11.
- Regulation (EU) 2024/1689, the Artificial Intelligence Act: Articles 9, 12–14, 26–27, 72 and 86, and Annex III.
- [Microsoft Agent Framework documentation](https://learn.microsoft.com/agent-framework/).
- [CloudEvents 1.0 specification](https://cloudevents.io/).

## Licence

Licensed under the [MIT License](LICENSE). Copyright (c) Microsoft Corporation.

The console's two fonts, Inter and Source Serif 4, are third-party and keep their own licence, the SIL Open Font License 1.1 ([ui/static/fonts](src/governed_case_agents/ui/static/fonts/README.md)).
