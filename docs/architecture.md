---
title: Architecture notes (version 1.0)
description: Design and implementation of supervised agents and deterministic court procedures.
ms.date: 2026-12-17
---

This page describes how the slices are built and which Agent Framework behaviours they rely on. The architecture decisions themselves are indexed in [adr/README.md](adr/README.md).

## Sequence of the completeness check and the deficiency branch

Before the check, every filing, and every corrected filing the claimant sends, passes the injection gate (ADR-013): a calibrated decision on the whole Form A document, made before any agent or engine reads it. A filing held by the gate waits for a registrar like any other gate, at a checkpoint. A filing that passes, or that a registrar releases, then goes through the Translation node if it is in another language, which adds a Lithuanian working copy of the free text (ADR-006); a filing in Lithuanian skips it.

```mermaid
sequenceDiagram
  autonumber
  participant Intake
  participant Node as Completeness node
  participant Agent as Filing Completeness agent
  participant MW as Policy middleware
  participant Store as Case store and outbox
  participant Gate as Registrar gate
  participant Reg as Registrar
  participant Wait as Rectification wait
  participant Judge as Judge gate
  Intake->>Store: create case (Received)
  Intake->>Node: MatterRef
  Node->>Agent: run(case bound via function_invocation_kwargs)
  Agent->>MW: get_filing / run_checklist (READ)
  MW-->>Agent: allow, then the tool runs
  Agent->>MW: send_form_b_notice (ACT)
  MW->>Store: proposal (pending_approval)
  MW-->>Agent: "pending approval", the tool does not run
  Agent-->>Node: JSON answer
  Node->>Node: deterministic floor and consistency checks
  Node->>Store: Checked, then Deficient
  Node->>Gate: GateRequest (codes, notice preview, security flags)
  Gate-->>Reg: request_info, checkpoint saved, run stops
  Reg->>Gate: GateDecision (resumed from the checkpoint, any process)
  Gate->>MW: re-check the policy bounds of the approved codes
  Gate->>Store: send Form B (idempotency key), AwaitingRectification
  Gate->>Wait: RectificationRequest (codes, sent at, time limit)
  Wait-->>Wait: request_info, checkpoint saved, run stops
  alt the claimant replies
    Wait->>Store: corrected application, AwaitingRectification to Received
    Wait->>Node: MatterRef, and the agent checks again
  else the court clock passes the time limit
    Wait->>Store: Form D drafted from a template, RejectionDrafted
    Wait->>Judge: SignatureRequest
    Judge-->>Judge: request_info, checkpoint saved, run stops
    Judge->>Store: a judge signs: Rejected, signed Form D sent once
  end
```

Every arrow that changes state or calls a tool writes an audit event: a transition, a policy decision, a tool call, a proposal, a gate request or decision, or a notice sent.

The wait after Form B is a third kind of stop, besides the two human gates: it ends on an event (the claimant's reply) or on a timer (the time limit). Both reach it the same way, as a response to its pending request. A time-limit event that arrives before the court clock reaches the limit only renews the wait, so a premature trigger cannot reject anything.

## Where state lives

| State | Version 1.0 (local) | Production design |
|---|---|---|
| Case record, proposals, review tasks, drafts, corrections, model runs | `.gca/cases/<case>.json` | Case-management system via MCP, mock LITEKO on Cosmos DB (ADR-002) |
| Outbox (side effects) | `.gca/outbox/<case>.jsonl`, idempotent per key | Service Bus and the e-delivery integration |
| Workflow checkpoints | `.gca/checkpoints/`, plain JSON with typed tags and no pickle (`core/checkpoints.py`) | Cosmos DB, or the durable-task backend (ADR-001) |
| Audit trail | `.gca/audit/<case>.jsonl`, hash-chained CloudEvents | Immutable Blob Storage with WORM, plus Confidential Ledger anchors (ADR-010) |
| Court clock | `.gca/clock.json`, an offset from real time | The real clock; timers fire from Service Bus scheduled messages (ADR-001) |
| Ledger: draw commitments and reveals, abandoned draws, the president's decisions | `.gca/ledger/ledger.jsonl`, hash-chained, with receipts; wall-clock time | Azure Confidential Ledger (ADR-004, ADR-010) |
| Offline witness for randomness | `.gca/witness/witness.json`: the secret chain seed, never in a bundle | An independent witness run by another authority, or the drand beacon alone (ADR-004) |
| Hearing bookings: judge, courtroom and interpreter per start time | `.gca/calendar/bookings.json`, written under a lock; a booking that clashes is refused | The court's calendar in the case-management system, booked in a transaction (ADR-005) |
| Runs in progress, and committed runs not yet written out | `.gca/runs/<case>.json` (the marker) and `.gca/journal/<case>.json` | One Cosmos DB transactional batch per run on the case's partition; Service Bus redelivery in place of the marker scan (ADR-001) |

**In the Azure deployment** every store keeps the same files through one storage layer (`core/statefs.py`), so no store changed:
- **Append-only files.** The audit trails, the governance trail and the ledger are append blobs in a container whose immutability policy allows appends only.
- **Everything else.** Case records, outboxes, runs, journals, checkpoints, the court clock and the bookings are items in a serverless Cosmos DB container, one item per file, reached over a private endpoint. An append to an item is checked against its ETag.
- **Checkpoints.** They are plain JSON with typed tags, so nothing stored is unpickled, and loading builds only registered types (`core/checkpoints.py`).
- **Anchors.** Each ledger entry, and each case's audit head after every write, is anchored in Azure Confidential Ledger when one is configured (`core/anchors.py`, `gca anchors`). A trail cut short, or rewritten with every hash recomputed, still verifies by itself but no longer matches its anchors.
- **Service Bus.** After a run commits, its notices go to the `notices` queue, which stands in for e-delivery. A wait with a deadline gets a message scheduled on `time-limits` for the moment the deadline falls (`core/messaging.py`). The console receives each time limit when it falls and ends the wait if the matter still waits for that request. A message whose handling fails is delivered again; after ten deliveries (the queues' `maxDeliveryCount`) Service Bus dead-letters it, and `gca bus` lists the dead letters with their reason for an official. Nothing hands them to *needs attention* by itself yet.
- **Retries and circuit breakers.** The model clients make a failed call up to three times, with jittered backoff and the service's `Retry-After` (the OpenAI SDK's defaults). The REST calls to the decision API and to Azure AI Translator do the same through `core/resilience.py`, for timeouts, dropped connections, 408, 429 and 5xx, and for nothing else, and start no new attempt after 30 seconds, since a decision in the console waits a minute at most for its run. Each model, the decision service and the translator also have a circuit breaker per process: after five failures in a row, calls fail at once for 30 seconds, then one trial call decides whether the breaker closes. Every caller already had a safe path for a failed call (a matter to an official, a template explanation, pre-approval, the original text), so an open breaker only takes that path sooner, and the record says the calls were paused.
- **What stays.** One process supervises every matter, so the journal stays the commit point. Cosmos DB's partition transactions would replace it only once several replicas write.

## Each run commits as a unit (ADR-001)

A run is the work between two pauses: a filing, an event or a decision arrives, the workflow resumes from the matter's pause checkpoint, and it stops at the next gate or wait. `core/runs.py` makes every run all or nothing:

1. **Marker.** Before the run starts, `runs/<case>.json` records what was delivered (the filing, or the event or decision with the request it answers) and the version of the record. One run of a case at a time in a process; a run that started from an older version than the record now has cannot commit (`RunConflict`).
2. **Staging.** While the run works, the case store and the audit trail hold the case's writes in memory (`core/staging.py`), and so does the governance store for the earned-autonomy outcomes the run produces. Only code inside the run sees them, through a context variable; the console and every other process read the last committed record, so nobody sees half a step.
3. **Commit.** When the run ends, its record, messages, audit events and outcomes go into `journal/<case>.json` in one atomic file replace, which is the commit point. They are then written out and the journal and marker removed. Writing out is safe to repeat: events by ID, messages by idempotency key, outcomes by ID.
4. **Failure.** A run that raises leaves nothing and clears its marker. The decision was refused, and the matter still waits where it waited.
5. **Recovery.** A worker that dies leaves its marker, and perhaps its journal. `recover()` (`gca recover`, and `gca serve` at start) writes out every journal, then delivers each remaining marker's event again. The matter still waits at the checkpoint the run started from, so the run starts again from there.

Writes outside the case cannot wait for the commit, because other matters must see them at once. Each is made safe to repeat instead. A draw's commitment is written before its randomness exists, so a commitment that a dead worker left is completed with its committed round and pool, never replaced: killing a worker cannot buy a second draw (`draw.unfinished`, `draw.complete`). The president's decision is written to the ledger once per draw. The witness keeps its seed before it publishes the anchor. A case holds one hearing booking at most, and its own booking never counts as a clash.

`tests/test_orchestration.py` kills the worker before every write that outlives it, in every step of three scenarios (order to enforceability, rectification, and opposition to the hearing), and once inside the first node. A new worker recovers, and the matter must be exactly where an uninterrupted run is: the same messages once each, the same audit trail, ledger, bookings and evidence, and one commitment per draw. Random event orders over many matters, with the invariants checked after every event, are in `simulation.py` (`gca simulate`, ADR-001's gate-invariant and load tests).

## Sequence after the completeness check

```mermaid
sequenceDiagram
  participant Node as Allocation node
  participant L as Ledger
  participant B as drand beacon
  participant AA as Allocation agent
  participant P as Court president
  participant OD as Order Drafting agent
  participant V as Verifier and critic
  participant J as Assigned judge
  Node->>Node: eligible pool and weights from rules and the roster snapshot
  Node->>L: commit pool hash and target round (receipt)
  B-->>Node: the round, published after the commitment
  Node->>L: reveal seed and outcome (receipt)
  Node->>AA: explain the result and propose it
  AA-->>Node: proposal (must name the drawn judge)
  Node->>P: gate: approve, or reject on a listed ground
  P->>L: approval (or rejection, then a new draw)
  P->>OD: Allocated: draft Form E
  loop at most three drafts
    OD->>V: description of the claim, sources, citations
    V-->>OD: issues from the deterministic checks, then the critic
  end
  OD->>J: gate: fields with sources, confirmations, edit, sign
  J-->>J: Issued, then wait for service, then 30 days for an opposition
  J->>J: no opposition: Form G from the record, signed: Enforceable
```

The draw service, not an agent, selects the judge. The Allocation agent reads only counts and the outcome through `get_allocation_result`, and its proposal must name the judge the draw selected, or the matter goes to an official. If drand cannot be reached, the draw is recorded in the ledger as abandoned, with the reason, and the offline witness supplies the randomness for the next sequence number, so an auditor can tell a failure from a re-roll.

## Sequence after an opposition

```mermaid
sequenceDiagram
  participant S as Scheduling node
  participant CP as CP-SAT solver
  participant F as Firm agents (A2A shape)
  participant PP as Parties' portal
  participant MG as Message gate
  participant SA as Scheduling agent
  participant R as Registrar
  participant J as Assigned judge
  S->>CP: judge, courtrooms, interpreters, notice, horizon, slots already offered, adjourned days
  CP-->>S: up to 3 slots on different days
  par the same offer and window to every party
    S->>F: message/send: case reference, role, round, slots, deadline
    F-->>S: structured answer per slot, and free text
  and
    S->>PP: the same offer as a notice
    PP-->>S: answer, or silence when the window closes
  end
  S->>MG: each party's free text
  MG-->>S: flagged or clear: shown to the registrar, never acted on
  S->>S: resolve: the slot every party can attend, best combined rank, then earliest
  alt no common slot, fewer than 3 rounds
    S->>CP: a new round with new times
  else no common slot after 3 rounds
    S->>R: the court sets the date (exception)
  else a common slot
    S->>SA: propose and explain the resolved slot
    SA-->>S: book_hearing(slot): any other slot is denied by the middleware
    S->>R: gate: approve the booking, or reject for a new round
  end
  R->>S: approved: booked, the same notice to both parties
  J->>S: adjournment signed: booking released, new rounds, never on the adjourned day
```

The design keeps the model away from the choice. The solver chooses what is offered, and resolution depends only on the structured answers, never on the order in which they came. The Scheduling agent proposes and explains from those structured facts alone: it never reads a party's free text, because its explanation goes into the notice to both parties. A validator in the policy middleware denies `book_hearing` for any slot other than the resolved one, and the registrar approves. A firm's agent receives only its client's offer; it cannot reach the court except by its answer, which is validated against a schema; a malformed answer counts as no answer. The firms run in process here, so the A2A protocol's transport, discovery and authentication are not exercised: the envelope (`message/send` with one data part) and the agent cards are, so a remote transport can replace the in-process call without changing the protocol.

## Agent Framework behaviour this design relies on

Verified against `agent-framework-core` 1.23.0 with spikes and the test suite (30 October 2026):

| Behaviour | Used for | Evidence |
|---|---|---|
| A chat client composed as `FunctionInvocationLayer`, `ChatMiddlewareLayer`, `BaseChatClient` runs the full tool-calling loop. A bare `BaseChatClient` does not | Deterministic scripted model with real tool calls | `llm/scripted.py`; all workflow tests |
| `Agent.run(function_invocation_kwargs=...)` reaches every tool call as `FunctionInvocationContext.kwargs` | The supervisor, not the model, binds the case | `test_reading_another_case_is_denied`, injection test |
| A `FunctionMiddleware` that sets `context.result` and returns without calling `call_next()` stops the tool. The model receives the substituted result | Pre-approval, shadow and deny | `test_deficient_filing_waits_at_the_registrar_gate_and_sends_nothing` |
| `ctx.request_info(request, ResponseType)` with an `@response_handler` stops the run in `IDLE_WITH_PENDING_REQUESTS`. A new workflow instance resumes with `run(checkpoint_id=..., responses={request_id: ...})` | Human gates and resume after a restart | `test_resume_after_restart_sends_the_notice_once` |
| `FileCheckpointStorage.get_latest` orders checkpoints by timestamp. Python 3.12 on Windows reads a clock that ticks every 1 to 16 ms, so checkpoints written in quick succession can tie, and `get_latest` can return one from before the pause; the resume then fails with "No pending requests found". `Workflow.resolve_pause_checkpoint_id(request_ids)` returns the checkpoint that holds the pending requests | Each matter records its pause checkpoint with the pending request and resumes from that one, not from the latest | `test_a_matter_resumes_from_the_checkpoint_that_holds_its_request` |
| Checkpoint deserialization is restricted to registered types (`register_checkpoint_type`) | Message types are registered explicitly | `workflow.py` |
| `Agent(instructions=...)` passes the instructions to the chat client as `options["instructions"]`, not as a message in the list | The scripted client prepends them as a system message, so one offline script can play both law firms, each from its own instructions | `llm/scripted.py`; `test_an_adversarial_agent_cannot_force_a_slot_leak_data_or_stall_forever` |
| `configure_otel_providers(exporters=[...])` takes custom span exporters and turns on the instrumentation. A run emits `workflow.run` (`invoke_workflow` from agent-framework-core 1.25, after the OpenTelemetry GenAI conventions), `executor.process <node>`, `invoke_agent <agent>`, `chat <model>` with token counts, and `execute_tool <tool>` spans, plus `edge_group.process` and `message.send` for routing. Spans started under a remote parent context take its trace ID | One trace per case: each run of a matter starts under a parent whose trace ID is derived from the case ID, so lodging and every resumption, in any process, join one trace | `test_a_case_is_one_trace_across_lodging_and_resumption` |

Also found in the 1.23 packages and relevant to open ADR questions:
- `agent_framework.azure` ships `DurableWorkflowClient` and `WorkflowHitlContext`: durable workflow hosting, the fallback ADR-001 keeps in case checkpoint-and-resume proves insufficient.
- `agent_framework.foundry` ships `FoundryCheckpointStore` and `FoundryFunctionApprovalStore`.
- `agent_framework.security` ships an experimental label-tracking and policy-enforcement middleware, which is worth evaluating for ADR-003 layer 7.

## Live model authentication: what we learned

Connecting the first live models (30 October 2026) surfaced six behaviours worth knowing, the console (2 November 2026) a seventh, and the decision API (3 November 2026) an eighth:

| Behaviour | Consequence in the code |
|---|---|
| `az account get-access-token --tenant X` asks the CLI's **current account** for a token in tenant X. If that account isn't in X, the WAM broker wants interaction that a background process can't show, so the call hangs or is cancelled | `GCA_AZURE_SUBSCRIPTION` selects the account that owns a subscription (`AzureCliCredential(subscription=...)`), without changing the CLI's default |
| `AzureCliCredential` gives the CLI 10 seconds by default. A cold CLI start with the broker can exceed that | The factory allows 60 seconds |
| *Owner* has no data actions. Calling the Responses API needs `Microsoft.CognitiveServices/accounts/OpenAI/responses/write`, included in *Cognitive Services OpenAI User* | Documented in the README; assign the role on the resource |
| A new role assignment took about 30 minutes to work reliably on every endpoint host. Until then, identical calls failed intermittently with "401 Principal does not have access to API/Operation" | Model-service failures route the matter to a human (exception route). The audit records only the error type, because service messages can contain identities |
| The v1 endpoint works through `OpenAIChatClient(base_url=".../openai/v1", credential=...)` | `GCA_AZURE_OPENAI_BASE_URL` |
| Non-OpenAI models are different again. `grok-4.7` offers chat completions but not the Responses API. The decision API (`/providers/microsoft/v1/systemone`, for `Microsoft-Decision-1`) needs the data action `Microsoft.CognitiveServices/accounts/AIServices/providers/action`, which *Cognitive Services OpenAI User* lacks; *Foundry User* includes it | Chat-completions models need Agent Framework's `OpenAIChatCompletionClient`. Assign *Foundry User* on the resource before calling the decision API, and expect the same propagation delay |
| With a synchronous credential such as `AzureCliCredential`, the OpenAI client calls the token provider inside its async wrapper. Fetching a token runs `az`, which blocks the calling event loop for several seconds. Each new client fetches its own token | The console runs matters on its own background event loop, so the web server stays responsive. All runs share one client, which caches and refreshes the token: the first tool call came about 2 seconds after intake instead of about 9 |
| The decision API answers a `noul` question as `{"answers": {"<name>": {"type": "noul", "noul": 0.9998}}, "usage": {"input_tokens": 369, "output_tokens": 1}}`, with the underlying model (`microsoft-decision-1`) in `model`. The documentation shows the request but not this field | `core/decisions.py` reads the answer strictly: a missing answer, another type or a value outside 0 to 1 is a failure, and the gate takes the safe path. The REST clients for decisions and translation share one cached-token helper (`core/entra.py`) and call the service from a worker thread |

## The console

`gca serve` runs a FastAPI app (`ui/app.py`) with server-rendered pages and plain forms. One small script, served by the app, polls while an agent works and runs the light and dark switch. There is no third-party front-end code, only two fonts under the SIL Open Font License, served by the app itself, so a strict Content Security Policy applies, and form posts from other sites are refused. Pages are never cached; the fonts are cached for a year under versioned URLs.

- **One stylesheet, two themes.** Every colour in `ui/static/console.css` is a token with a light and a dark value (`light-dark()`). The browser's preference chooses, unless someone used the switch, which keeps the choice in a cookie that the server renders into the page, so it never flashes the wrong theme. Without JavaScript the switch posts to `/theme` instead.

- **No new powers.** Officials act only through the gates the workflow exposes. A decision, a reply or a signature resumes the matter from its checkpoint with `decide()`, `rectify()` or `sign()`, exactly as the CLI does, so the policy re-check, the role checks and the idempotent sends all apply.
- **Demonstration identities.** *Acting as* (registrar, court president, judge, court translator, clerk or governance board) is a cookie that stands in for sign-in. The console passes the chosen identity to the workflow, which applies the same role checks it applies to the CLI.
- **One job per matter.** `ui/worker.py` refuses a second operation on a matter while one is running, and runs at most two agents at a time to stay within model rate limits.
- **The record is the source of truth.** Pages are read from the case store and the audit trail, not from the worker's memory, so a restart loses nothing but the elapsed-time counters. The steps shown while the agent works are read from the audit trail as it is written.
- **Truthful versions.** A run can use the scripted model even when the console has a live one, to show the controls against a model that follows injected instructions. Its decision is then recorded with the same model version as its run.

## Design choices specific to version 1.0

- **The agent plans; the node routes.** The agent decides which tools to call. The workflow node decides where the matter goes, after checking the agent's answer against the deterministic checklist. A disagreement routes the matter to a human, never to a second model call.
- **One side-effect function.** `send_form_b` is shared by the agent's tool (post-review) and the registrar gate (pre-approval), so both paths use the same template, audit event and idempotency rule.
- **The gate re-checks policy.** An amended set of codes is evaluated against the same rule bounds as the agent's own call. A registrar cannot accidentally approve a rejection ground (X01) as a Form B item.
- **Plain-language summaries are written by code, not by a model.** The party view never depends on an LLM (ADR-010).
- **Rejections are drafted by code.** When the time limit passes, the court system fills the Form D template from the case record: the items Form B asked for, its date and the time limit. No model is involved, which keeps clear of a question ADR-007 leaves open for legal review: whether an agent may pre-draft a rejection, since rejecting is a judicial decision. The Order Drafting agent will add a verifier for model-written text.
- **A rectified application goes back to *Received*.** The original design routed it through *Translated*; without a Translation agent that would record a translation that never happened. The graph has both routes, and the system takes the one that matches the facts.
- **Each round gets its own notice.** A corrected application that is still deficient gets a new Form B: the idempotency key includes the number of corrections received, so a replay still cannot send the same round twice.
- **Model runs are recorded.** Each agent run stores its model, duration and token counts in the case record and in the audit event for the check. The console sums them per case and per session.
- The default demo uses `mistral-large-4-latest` for the generative agents and `gpt-6.3-astra` for the tool-free critic. Both use Agent Framework's Chat Completions client in this pairing. Code checks the sources, numbers and citations before review. After at most three drafts, unresolved issues go to an official. [Compare the pairs and independent critic trials](../evals/README.md#mistral-large-4-as-lead-or-critic).
- **Translations are working copies, never inputs to decisions.** The completeness check reads the original; the drafter may read the English copy but must cite the originals, and the verifier checks numbers against the originals. A translation that loses a number, a reference or a name is withheld rather than shown.
- **A court translator approves what is sent or relied on** (ADR-006, tiers 2 and 3). After every run, each document it sent to a party abroad, in a language the party may not read, becomes a task for the court translator, with the Translation agent's draft in the party's language and the same preservation checks; a draft that fails one is withheld from the translator too. The task is recorded in the run, so it commits with the document. `approve_translation()` is outside the graph, like a post-review, and commits as a run of its own: only the Translation agent's approver role in the policy (`certified_translator`) may approve, the translation then goes to the outbox once, linked to its original's idempotency key, and a dead worker's approval is delivered again by `recover`. No autonomy mode reaches it, because the agent has no tool that sends: ADR-006 makes the translator's approval unconditional, so it is a gate in code, not a policy mode. The evidence description's translation becomes a certification task the same way; certifying it sends nothing. The original is sent at once and stays authoritative. The gate fails closed: a party abroad whose language the court cannot tell (a country with several official languages, or none given) still gets a task, and the translator chooses the language. A certification task for evidence the claimant has since corrected or removed is withdrawn, and approval checks that the evidence is still the case's.
- **The injection gate only ever withholds.** Its probability can hold a filing for a person, or withhold consequential tools by lowering post-review to pre-approval for the case; it never grants anything, and it decides nothing about the case (ADR-013). The lowered mode is applied as a per-case policy engine, so the audit trail records the overridden policy version. Once a case has had tools withheld, it keeps that for its whole life, even if a later filing screens clear.
- **Per-case confidence only ever withholds, too.** The completeness checks ask `Microsoft-Decision-1` about the free-text requirements once, before the agent runs, and the confidence of any later proposal is computed from those answers, so acting costs no extra call. The policy middleware takes a confidence hook (`core/middleware.py`) that it consults only when the policy already allows an action with post-review; below the threshold, or with no decision, the action becomes a proposal for a person. The hook is never consulted for any other outcome, so it cannot grant what the policy withholds.
- **Telemetry is keyed by case, and holds no content.** Each run of a matter's workflow is wrapped in a `case <operation>` span whose trace ID is derived from the case ID (`core/telemetry.py`), so a case is one trace across days and processes. Waits at gates are recorded as spans when the decision arrives, with the court time they covered as an attribute; calibrated decisions and machine translation get spans of their own. Agent Framework's sensitive-data capture stays off, so spans carry models, tokens, timings and decisions, never prompts or party text. The cost per case, latency per step, gate waits, overrides and stage times are computed from the case records and the audit trail (`operations.py`), so they hold whether tracing is on or not.
- **Earned autonomy is evidence-driven, and only demotion is automatic** (ADR-003). Each time a person judges the Filing Completeness agent's latest result (the registrar's decision on its Form B proposal, a post-review of a notice it sent, or a registrar's own check after taking a matter over), the workflow records an outcome once, with the per-case confidence the agent had. Blocked out-of-policy calls are recorded too. The monitor in `core/autonomy.py` reads the evidence since the agent's last change: a critical error (a wrong notice sent, or a false "complete"), agreement below the drift threshold over a full window, or repeated denials moves the agent one step down at once. A promotion is only ever proposed; the governance role's approval applies it. Every change is appended to `governance/changes.jsonl` and to a hash-chained governance trail, and the runtime applies the changes on top of the policy file, so every later audit event carries the new policy version (`|gov-<n>`). A run that overrides the mode is still judged against the governed mode, which the monitor alone moves.
- **The gate is evaluated, not bypassed.** `gca eval` turns the gate off for the workflow runs, so the agent is still measured on the injection attempt, and asks the gate about every labelled filing separately. Only the evaluation harness can turn the gate off; the console and the CLI's run commands cannot.
- **A held filing keeps the model it was lodged with.** No agent has run when the gate holds a filing, so the console resumes a release with the model recorded at intake. A filing lodged on the scripted stand-in is still screened by the console's decision model.
- **The judge persona acts as the assigned judge.** Only the judge allocated to a case can sign its order, so *Acting as: Judge* signs as that judge; before allocation, as the duty judge. The workflow checks the identity, not the console.
- **Waiting for a party does not block the page.** A decision that starts agent work (an approval followed by drafting, a reply followed by a new check) returns at once, and the case page shows the agents' steps as they happen.
