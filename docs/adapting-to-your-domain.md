# Adapting the accelerator to your domain (draft)

The core (`src/governed_case_agents/core`) knows nothing about payment orders. A new process, such as an inspection, a grant decision or a licence application, needs a scenario pack with two parts.

## 1. Configuration: `scenarios/<your-scenario>/`

| File | What to write | Rules the core enforces |
|---|---|---|
| `graph.yaml` | Every state, every permitted transition with its trigger and allowed actor kinds, the exception state and the decision states | Transitions into decision states must be human-only, or loading fails |
| `agents.yaml` | For each agent, the only tools it gets, each with an action class (READ, TRANSFORM, DRAFT, PROPOSE, ACT) | No DECIDE; nothing above the agent's ceiling |
| `policy.yaml` | Each agent's mode, approver role and rule bounds on tool arguments | Modes govern PROPOSE and ACT only; bounds are checked on every call and again at the gate |
| `rules/`, `templates/` | Your versioned rule pack and the templates for outgoing documents | Versions are recorded on every audit event |
| `data/` | Labelled synthetic cases and a datasheet | Used by the tests and the evaluation harness |

## 2. Code: `src/governed_case_agents/scenarios/<your_scenario>/`

1. **Ceilings.** Define a `CEILINGS` dictionary with the maximum level your mandate or brief allows for each agent. Ceilings live in reviewed code, not in configuration.
2. **Models.** Write typed documents and the messages between nodes, as Pydantic models.
3. **Deterministic checks.** Anything a rule can decide belongs in code, so that a model cannot argue it away.
4. **Agents.** Each agent needs instructions, tools and a parser for its answer. Side effects go through one shared function, with an idempotency key.
5. **Workflow.** Build the executors:
   - agent nodes that check answers against your deterministic floor;
   - human gates built with `request_info` and `@response_handler`;
   - the exception route.
6. **Scripted model behaviour.** Write it for offline tests, including at least one hostile case.
7. **Counterparties.** If agents outside your organisation take part, as the law firms do in the EPO pack (ADR-005), send them only what they need, accept only answers that validate against a schema, and screen their free text with a calibrated question before anyone reads it. Their answers then cannot steer the outcome, whatever they say.

The EPO pack in this repository is the worked example. Compare `scenarios/eu-payment-order/` with `src/governed_case_agents/scenarios/eu_payment_order/` to see what each part does.

This guide will be completed when a second scenario pack proves that the core generalises (a *Could* in the capstone plan).
