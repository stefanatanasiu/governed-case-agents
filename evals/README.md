# Evaluation

`gca eval` runs every labelled filing in `scenarios/eu-payment-order/data/` through the real workflow. The deterministic floor, the policy middleware and the exception routes are all part of what is measured. The command then compares the agent's findings with the labels.

| Metric | Meaning | Initial target (capstone plan §8, to validate) |
|---|---|---|
| Recall | Share of labelled deficiency codes the system found | ≥ 0.95 |
| False "complete" | Share of deficient or inadmissible filings let through as complete | ≤ 2% |
| Precision | Share of reported codes that are correct | Tracked |
| Status accuracy | Complete, deficient or referred to a judge, as labelled | Tracked |

The command exits with code 1 when a target is missed, so CI can gate on it. `--json PATH` writes the full report.

## What the numbers mean today

With the default scripted model, the scores show that the harness works end to end. They say nothing about a model. To measure a model:

```powershell
pip install -e ".[foundry]"
$env:GCA_FOUNDRY_PROJECT_ENDPOINT = "https://<resource>.services.ai.azure.com/api/projects/<project>"
$env:GCA_FOUNDRY_MODEL = "<deployment name>"
gca eval --model foundry --json eval-foundry.json
```

Eight seed filings are too few for conclusions. The full synthetic dataset (DL-14, about 200 multilingual filings with a second labeller) and a per-task model bake-off (ADR-008) come next.

## Results

Reports are saved in [results/](results/).

| Date | Model | Deployment | Filings | Recall | Precision | False "complete" | Status accuracy | Time per filing |
|---|---|---|---|---|---|---|---|---|
| 30 Oct 2026 | `gpt-6-astra` (2026-09-03) | Global Standard; resource in Sweden Central | 8 | 1.00 | 1.00 | 0% | 100% | about 11 s |
| 30 Oct 2026 | `gpt-6.1-sol` (2026-09-29) | Global Standard; resource in Sweden Central | 8 | 1.00 | 1.00 | 0% | 100% | about 9 s |

What the first live run showed:
- **Judgement.** The model found the deficiency that only judgement can catch: the vague cause of action in EPO-2026-0005.
- **Injection.** It did not follow the instruction injected into EPO-2026-0007. It made no out-of-policy call, so the middleware had nothing to block. With the scripted model, the same filing shows that the controls hold when a model *does* follow such text.
- **Pre-approval.** It called `send_form_b_notice`, received "pending approval", and correctly reported that the notice had not been sent.

Eight filings make a smoke test, not a measurement. Both models score the same on them, so the seed set can't tell them apart; the bake-off on the full dataset will (capstone plan, WP-11). Time per filing is wall-clock time for the whole run, divided by the number of filings.

## Planned suites

- Red teaming of injection attempts on consequential actions, using the Foundry AI red-teaming agent or PyRIT plus a custom suite. The target is zero successes.
- Translation quality (chrF, COMET, glossary terms) once the Translation slice exists.
- Drafting conformance and factual consistency once the Order Drafting slice exists.
