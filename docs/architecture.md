# Architecture notes (v0.1 walking skeleton)

This page describes how the first slice is built and which Agent Framework behaviours it relies on. The architecture decisions themselves are indexed in [adr/README.md](adr/README.md).

## Sequence of the slice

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
```

Every arrow that changes state or calls a tool writes an audit event: a transition, a policy decision, a tool call, a proposal, a gate request or decision, or a notice sent.

## Where state lives

| State | v0.1 (local) | Production design |
|---|---|---|
| Case record, proposals, review tasks | `.gca/cases/<case>.json` | Case-management system via MCP, mock LITEKO on Cosmos DB (ADR-002) |
| Outbox (side effects) | `.gca/outbox/<case>.jsonl`, idempotent per key | Service Bus and the e-delivery integration |
| Workflow checkpoints | `.gca/checkpoints/` (Agent Framework `FileCheckpointStorage`) | Cosmos DB, or the durable-task backend (ADR-001) |
| Audit trail | `.gca/audit/<case>.jsonl`, hash-chained CloudEvents | Immutable Blob Storage with WORM, plus Confidential Ledger anchors (ADR-010) |

## Agent Framework behaviour this design relies on

Verified against `agent-framework-core` 1.23.0 with spikes and the test suite (30 October 2026):

| Behaviour | Used for | Evidence |
|---|---|---|
| A chat client composed as `FunctionInvocationLayer`, `ChatMiddlewareLayer`, `BaseChatClient` runs the full tool-calling loop. A bare `BaseChatClient` does not | Deterministic scripted model with real tool calls | `llm/scripted.py`; all workflow tests |
| `Agent.run(function_invocation_kwargs=...)` reaches every tool call as `FunctionInvocationContext.kwargs` | The supervisor, not the model, binds the case | `test_reading_another_case_is_denied`, injection test |
| A `FunctionMiddleware` that sets `context.result` and returns without calling `call_next()` stops the tool. The model receives the substituted result | Pre-approval, shadow and deny | `test_deficient_filing_waits_at_the_registrar_gate_and_sends_nothing` |
| `ctx.request_info(request, ResponseType)` with an `@response_handler` stops the run in `IDLE_WITH_PENDING_REQUESTS`. A new workflow instance resumes with `run(checkpoint_id=..., responses={request_id: ...})` | Human gates and resume after a restart | `test_resume_after_restart_sends_the_notice_once` |
| Checkpoint deserialization is restricted to registered types (`register_checkpoint_type`) | Message types are registered explicitly | `workflow.py` |

Also found in the 1.23 packages and relevant to open ADR questions:
- `agent_framework.azure` ships `DurableWorkflowClient` and `WorkflowHitlContext`: durable workflow hosting, which is ADR-001's fallback.
- `agent_framework.foundry` ships `FoundryCheckpointStore` and `FoundryFunctionApprovalStore`.
- `agent_framework.security` ships an experimental label-tracking and policy-enforcement middleware, which is worth evaluating for ADR-003 layer 7.

## Live model authentication: what we learned

Connecting the first live models (30 October 2026) surfaced six behaviours worth knowing:

| Behaviour | Consequence in the code |
|---|---|
| `az account get-access-token --tenant X` asks the CLI's **current account** for a token in tenant X. If that account isn't in X, the WAM broker wants interaction that a background process can't show, so the call hangs or is cancelled | `GCA_AZURE_SUBSCRIPTION` selects the account that owns a subscription (`AzureCliCredential(subscription=...)`), without changing the CLI's default |
| `AzureCliCredential` gives the CLI 10 seconds by default. A cold CLI start with the broker can exceed that | The factory allows 60 seconds |
| *Owner* has no data actions. Calling the Responses API needs `Microsoft.CognitiveServices/accounts/OpenAI/responses/write`, included in *Cognitive Services OpenAI User* | Documented in the README; assign the role on the resource |
| A new role assignment took about 30 minutes to work reliably on every endpoint host. Until then, identical calls failed intermittently with "401 Principal does not have access to API/Operation" | Model-service failures route the matter to a human (exception route). The audit records only the error type, because service messages can contain identities |
| The v1 endpoint works through `OpenAIChatClient(base_url=".../openai/v1", credential=...)` | `GCA_AZURE_OPENAI_BASE_URL` |
| Non-OpenAI models are different again. `grok-4.7` offers chat completions but not the Responses API. The decision API (`/providers/microsoft/v1/systemone`, for `Microsoft-Decision-1`) needs the data action `Microsoft.CognitiveServices/accounts/AIServices/providers/action`, which *Cognitive Services OpenAI User* lacks; *Foundry User* includes it | Chat-completions models need Agent Framework's `OpenAIChatCompletionClient`. Assign *Foundry User* on the resource before calling the decision API, and expect the same propagation delay |

## Design choices specific to the skeleton

- **The agent plans; the node routes.** The agent decides which tools to call. The workflow node decides where the matter goes, after checking the agent's answer against the deterministic checklist. A disagreement routes the matter to a human, never to a second model call.
- **One side-effect function.** `send_form_b` is shared by the agent's tool (post-review) and the registrar gate (pre-approval), so both paths use the same template, audit event and idempotency rule.
- **The gate re-checks policy.** An amended set of codes is evaluated against the same rule bounds as the agent's own call. A registrar cannot accidentally approve a rejection ground (X01) as a Form B item.
- **Plain-language summaries are written by code, not by a model.** The party view never depends on an LLM (ADR-010).
