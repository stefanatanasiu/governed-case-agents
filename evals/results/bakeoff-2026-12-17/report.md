---
title: "Payment order model bake-off: 2026-12-17"
description: Filing, agent, review and translation scores on synthetic payment orders.
---

The filing check measures the lead with the rules and decision service. The critic reviews order drafts only. Costs use measured usage at the assumed rates in each JSON file, not Azure invoices.

## Filing completeness

| Lead                                                               | Decision service    | Filings | Recall | Precision | False 'complete' | Status accuracy | Free-text checks proposed | P95 a filing | Cost per 1,000 | Targets |
| ------------------------------------------------------------------ | ------------------- | ------- | ------ | --------- | ---------------- | --------------- | ------------------------- | ------------ | -------------- | ------- |
| [mistral-large-4-latest](completeness-mistral-large-4-latest.json) | decision:Decision-1 | 200     | 1.000  | 1.000     | 0.00%            | 100.0%          | 100.0%                    | 101.6 s      | €15.42         | met     |
| [gpt-6.3-astra](completeness-gpt-6.3-astra.json)                   | decision:Decision-1 | 200     | 1.000  | 1.000     | 0.00%            | 100.0%          | 100.0%                    | 28.7 s       | €15.48         | met     |
| [gpt-6.1-sol](completeness-gpt-6.1-sol.json)                       | decision:Decision-1 | 200     | 1.000  | 1.000     | 0.00%            | 100.0%          | 100.0%                    | 17.9 s       | €15.59         | met     |

## Allocation, order drafting and scheduling

First-pass counts, fact coverage and consistency include all attempted cases. Citations and templates use completed drafts. Scheduling counts only reached hearings.

| Lead                                                         | Critic                 | Allocation correct | Drafts | First pass | Facts covered | Consistent | Citations valid | Template | Scheduling correct |
| ------------------------------------------------------------ | ---------------------- | ------------------ | ------ | ---------- | ------------- | ---------- | --------------- | -------- | ------------------ |
| [mistral-large-4-latest](agents-mistral-large-4-latest.json) | gpt-6.3-astra          | 100.0%             | 20/20  | 15/20      | 100.0%        | 100.0%     | 100.0%          | 100.0%   | 100.0% of 20       |
| [gpt-6.3-astra](agents-gpt-6.3-astra.json)                   | mistral-large-4-latest | 100.0%             | 20/20  | 20/20      | 100.0%        | 100.0%     | 100.0%          | 100.0%   | 100.0% of 20       |
| [gpt-6.1-sol](agents-gpt-6.1-sol.json)                       | Mistral-Large-3        | 100.0%             | 16/20  | 12/20      | 80.0%         | 80.0%      | 100.0%          | 100.0%   | 100.0% of 16       |

## Time and estimated cost by stage

Time is P95. Allocation time starts at lodging, so it overlaps the filing measurement. Costs cover agent tokens per 1,000 attempts at that stage. Drafting includes review and revisions.

| Lead                   | To allocation | Drafting | Scheduling | Allocation cost | Drafting cost | Scheduling cost |
| ---------------------- | ------------- | -------- | ---------- | --------------- | ------------- | --------------- |
| mistral-large-4-latest | 54.5 s        | 35.7 s   | 162.7 s    | €7.98           | €10.47        | €8.20           |
| gpt-6.3-astra          | 30.7 s        | 154.5 s  | 39.4 s     | €6.06           | €19.25        | €6.98           |
| gpt-6.1-sol            | 24.7 s        | 36.6 s   | 36.6 s     | €6.34           | €11.57        | €7.00           |

## Independent critic checks

Each critic reads the same reference passages and two changes per passage. A flag means a nonempty issues list. Inspect the issues before treating a flag on a reference as a false alarm.

| Critic                                                       | Wrong due date flagged | False payment flagged | Unchanged passage flagged |
| ------------------------------------------------------------ | ---------------------- | --------------------- | ------------------------- |
| [gpt-6.3-astra](critic-gpt-6.3-astra.json)                   | 20/20                  | 20/20                 | 1/20                      |
| [mistral-large-4-latest](critic-mistral-large-4-latest.json) | 20/20                  | 20/20                 | 3/20                      |
| [Mistral-Large-3](critic-Mistral-Large-3.json)               | 20/20                  | 20/20                 | 8/20                      |

## Translation engines (working copies into Lithuanian)

| Engine                                                                  | Filings | Glossary terms used | Working copies withheld | Engine failures | P95 a filing |
| ----------------------------------------------------------------------- | ------- | ------------------- | ----------------------- | --------------- | ------------ |
| [azure-ai-translator-3.0](translation-azure-translator.json)            | 60      | 159/159 (100.0%)    | 0                       | 0               | 2.4 s        |
| [model:mistral-large-4-latest](translation-mistral-large-4-latest.json) | 60      | 158/159 (99.4%)     | 2                       | 0               | 252.5 s      |
| [model:gpt-6.3-astra](translation-gpt-6.3-astra.json)                   | 60      | 159/159 (100.0%)    | 0                       | 0               | 14.1 s       |
| [model:gpt-6.1-sol](translation-gpt-6.1-sol.json)                       | 60      | 159/159 (100.0%)    | 0                       | 0               | 22.3 s       |
