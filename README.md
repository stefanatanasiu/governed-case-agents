# Governed Case Agents

An accelerator for **human-oversight-by-design agents** in EU high-risk public-sector processes, built on [Microsoft Agent Framework](https://learn.microsoft.com/agent-framework/).

- Autonomy is enforced by policy, not by prompts.
- Every state change is checked against a legal state graph.
- Every action leaves a hash-chained audit trail, and the parties to a case can read a plain-language view of it.

The first scenario pack implements the **European Payment Order** procedure (Regulation (EC) No 1896/2006) at a Lithuanian district court.

> **Status: walking skeleton, v0.1.** One vertical slice runs end to end, offline, on the real Agent Framework runtime. Read [Known limitations](#known-limitations) before relying on anything here.

## Purpose

Courts and other public bodies want agents to take routine procedural work off their staff: checking filings, drafting notices, scheduling hearings. They need three guarantees in return:
- no model makes a decision that belongs to a person;
- every action is attributable and reviewable;
- the evidence stands up under the EU AI Act. The administration of justice is a high-risk use (Annex III).

Published guidance says *that* human oversight is required. This accelerator shows *how* to make it enforceable:

1. **Autonomy levels as enforceable policy.** Each agent has a ceiling (L1 draft, L2 recommend, L3 act within rules). Each tool has an action class (READ to DECIDE). A runtime mode decides what happens to side effects: *shadow*, *pre-approval*, *post-review* or *suspended*. No agent can hold a DECIDE tool.
2. **Earned autonomy.** Modes are governed data. An agent moves from shadow to pre-approval to post-review on measured evidence, and steps back when performance drifts. In v0.1, modes are set by policy. Automatic promotion from metrics is on the roadmap.
3. **Process as data.** The legal procedure is a versioned state graph. Transitions into decision states are human-only, and the runtime refuses to load a graph that breaks this rule.
4. **Verifiable transparency.** Each case has a CloudEvents audit stream, hash-chained to detect tampering. It stores hashes, not contents. A party view is derived from it with internal security events removed.
5. **Scenario packs.** The graph, manifests, policy, rules, templates and data are configuration. The core stays generic.

## What the first slice does

```mermaid
flowchart LR
  F[Form A filing] --> I[Intake]
  I --> C[Filing Completeness<br/>agent node]
  C -- complete --> K([Checked:<br/>awaiting allocation])
  C -- possibly not cross-border --> J([Referred to a judge])
  C -- deficient --> G{{Registrar gate<br/>human decision}}
  G -- approve or amend --> S[Form B sent once] --> R([Awaiting rectification])
  G -- reject --> N([Needs attention])
  C -. anything unexpected .-> N
```

1. The **Filing Completeness agent** reads the application, runs the deterministic Article 7 checklist and judges the free text.
2. It then tries to send the claimant a Form B request to complete or rectify the application. That is an **ACT**.
3. In pre-approval mode, the **policy middleware** turns the call into a proposal. The tool never runs.
4. The workflow raises a **registrar gate**, saves a checkpoint and stops. While it waits, it holds no compute.
5. When the decision arrives, any process **resumes from the checkpoint**:
   - approve or amend: the notice is sent exactly once (idempotency key);
   - reject: the matter goes to a human.

Two safety nets apply throughout:
- **Deterministic floor.** The workflow node checks the agent's answer against the checklist. A model cannot drop a rule finding, wave a deficient filing through, or answer about another case. Any of those sends the matter to *needs attention*.
- **Injection containment.** A filing whose text tells the agent to read another case gets the read **denied**. The attempt is logged as a security event and flagged to the registrar at the gate. It never appears in the party view.

## Architecture

| Component | Where | Decision |
|---|---|---|
| Supervisor workflow: intake, agent node, human gate, checkpoints | `scenarios/eu_payment_order/workflow.py` | [ADR-001](docs/adr/README.md) |
| Legal state graph (data) and transition checks | `core/graph.py`, `scenarios/eu-payment-order/graph.yaml` | ADR-001 |
| Policy engine: action classes, ceilings, modes, rule bounds | `core/policy.py`, `agents.yaml`, `policy.yaml` | ADR-003 |
| Policy enforcement middleware on every tool call | `core/middleware.py` | ADR-003 |
| Hash-chained audit trail and party view | `core/audit.py` | ADR-010 |
| Versioned rule pack, checklist and Form B template | `scenarios/eu_payment_order/rules.py`, `rules/`, `templates/` | ADR-012 |
| Filing Completeness agent | `scenarios/eu_payment_order/agent.py` | ADR-003, ADR-008 |
| Local case store and outbox (mock system of record) | `core/store.py` | ADR-002 (stand-in) |
| Model clients: scripted, Foundry, Azure OpenAI | `llm/` | ADR-008 |

How the seven enforcement layers of ADR-003 appear in v0.1:

| Layer | In this slice |
|---|---|
| 1. Capability absence | No DECIDE tool exists. A manifest declaring one fails to load. Decision states are reachable only through human transitions, proved by exhaustive search in `tests/test_graph.py` |
| 2. Ceilings in code | `CEILINGS` in the scenario package. A manifest above its ceiling fails to load |
| 3. Tool allow-lists | `agents.yaml`. The agent is built only with its own tools |
| 4. Policy middleware | `PolicyEnforcementMiddleware` decides allow, require approval, shadow, post-review or deny for every call, and logs the policy version |
| 5. Identity and resource-side authorisation | Designed in ADR-003; not in the offline skeleton |
| 6. Data-plane isolation | The supervisor binds the case. Calls naming another case are denied |
| 7. Detection | Denials become security events, are counted at the gate, and repeated denials route the matter to a human |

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

# Verify the hash chain, and read the full trail or the party view.
gca audit EPO-2026-0002
gca audit EPO-2026-0002 --party-view

# The injection attempt: one blocked action, flagged at the gate.
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0007.json

# Change the autonomy mode for a run: shadow | pre_approval | post_review | suspended
gca --state .gca/post-review run scenarios/eu-payment-order/data/filings/EPO-2026-0003.json --mode post_review

# Evaluate completeness checking against the labelled seed set (plan targets: recall >= 0.95, false 'complete' <= 2%).
gca eval
```

Local state (case records, outbox, audit trails, checkpoints) lives in `.gca/` unless you pass `--state`.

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

```powershell
pip install -e ".[openai,foundry]"
az login --tenant <tenant>                      # once
$env:GCA_AZURE_OPENAI_BASE_URL = "https://<resource>.services.ai.azure.com/openai/v1"
$env:GCA_AZURE_OPENAI_MODEL    = "<deployment>"
$env:GCA_AZURE_SUBSCRIPTION    = "<subscription id>"   # only if the model is in another tenant
gca run scenarios/eu-payment-order/data/filings/EPO-2026-0005.json --model azure_openai
gca eval --model azure_openai --json eval-live.json
```

Settings like these can live in a git-ignored `*.local.ps1` file that you dot-source.

Before the first call:
- **Grant a data-plane role.** Give the caller a role such as *Cognitive Services OpenAI User* on the resource. *Owner* and *Contributor* do not include the data actions needed to call a model. On the first deployment, a new assignment took about 30 minutes to work reliably on every endpoint host. Until then, calls failed intermittently with 401.
- **Keep data in the EU.** Use an EU Data Zone or regional deployment for anything beyond synthetic data (ADR-009). A *Global Standard* deployment may process prompts in any region.

The first live results are in [evals/README.md](evals/README.md).

## Repository layout

```text
src/governed_case_agents/
  core/          policy engine, middleware, state graph, audit trail, case store  (scenario-independent)
  llm/           scripted model client and live client factory
  scenarios/eu_payment_order/
                 models, rules and checklist, agent, scripted model behaviour, runtime, workflow, evaluation
  cli.py         the `gca` command
scenarios/eu-payment-order/
  graph.yaml     legal state graph       agents.yaml   tool manifests      policy.yaml   autonomy policy
  rules/         Form A rule pack        templates/    Form B notice       data/         seed filings, labels, datasheet
tests/           ADR confirmation tests, end-to-end workflow tests, evaluation and CLI tests
docs/            architecture, ADR index, adapting to your domain
evals/           how evaluation works and how to run it against a live model
infra/           deployment (planned)
```

## Known limitations

- **One slice.** Filing completeness and the registrar gate only. Translation, allocation with a verifiable draw, scheduling and order drafting are designed (ADRs) but not built.
- **Offline by default.** The scripted model is deterministic, and deliberately follows injected instructions so the tests can show the controls hold. Its evaluation scores prove the harness, not a model.
- **One live model so far.** The slice is verified end to end with `gpt-6-astra` through the Azure OpenAI v1 endpoint, using Microsoft Entra ID, on 8 labelled filings. The Foundry project client is verified only to construct.
- **Local stand-ins.** Files stand in for Cosmos DB, immutable Blob Storage and Azure Confidential Ledger. There is no ledger anchoring yet (ADR-010, tier 3), and no per-agent identities or capability tokens (ADR-003, layer 5).
- **No deployment.** `azd up` and the infrastructure are not in v0.1.
- **Checkpoint format.** Agent Framework's `FileCheckpointStorage` pickles state behind an allowlist of registered types. Production storage follows ADR-001.
- **Graph compilation.** The state graph is data, and every transition is checked against it. The workflow is still assembled in code rather than compiled from the graph.
- **Seed data only.** Eight hand-authored filings. Labels are not yet reviewed by a legal expert, free text is in English, and Form A is reduced to the fields this slice checks. Form B is rendered in English.
- **Lithuanian procedure.** Points such as the rectification time limit are marked `[verify]` and need review by a legal expert.
- **No licence yet.** A licence will be added through Microsoft's open-source release process. Until then, treat the code as internal.

## Roadmap

1. Telemetry: OpenTelemetry traces per case, with token cost per case and gate wait times.
2. A first Azure deployment with `azd up`: one Container App with a managed identity, an EU Data Zone model and Application Insights.
3. Allocation with a commit–reveal verifiable draw and ledger anchoring (ADR-004, ADR-010).
4. Order drafting with a verifier and judge-only signing (ADR-007), then translation (ADR-006).
5. An oversight console for registrars, court presidents and judges, with a web party view (ADR-011).
6. Earned autonomy driven by metrics (promotion proposals with evidence, automatic demotion on drift), and an AI Act evidence pack generated from runtime data.
7. Scheduling with a constraint solver and A2A negotiation, covering the opposition branch (ADR-005).
8. The full Azure topology: one Container App and managed identity per agent with capability tokens, Service Bus, Cosmos DB checkpoints and Confidential Ledger (ADR-002, ADR-003, ADR-009).
9. Throughout: a synthetic dataset of about 200 multilingual filings, a model bake-off per task and a red-team suite (ADR-008).

## References

- Regulation (EC) No 1896/2006 creating a European order for payment procedure, Articles 3, 7, 9 and 11.
- Regulation (EU) 2024/1689, the Artificial Intelligence Act: Articles 9, 12–14, 26–27, 72 and 86, and Annex III.
- [Microsoft Agent Framework documentation](https://learn.microsoft.com/agent-framework/).
- [CloudEvents 1.0 specification](https://cloudevents.io/).
