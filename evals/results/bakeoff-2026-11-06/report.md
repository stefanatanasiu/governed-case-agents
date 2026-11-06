# Model bake-off on DL-14, 2026-11-06

Each candidate is a deployment on the same Azure AI Services resource (Sweden Central, Global Standard). The critic (grok-4.7) and the decision model (Microsoft-Decision-1) stay fixed. Costs use the assumed price of €3 per million tokens for every model, so they compare token use, not list prices [verify].

## Filing Completeness agent (200 filings)

| Model | Recall | Precision | False 'complete' | Status accuracy | Free-text checks proposed | P95 a filing | Cost per 1,000 | Targets |
|---|---|---|---|---|---|---|---|---|
| gpt-6-astra | 1.00 | 1.00 | 0% | 100% | 100% | 23.5 s | €15.62 | met |
| gpt-6.1-sol | 1.00 | 1.00 | 0% | 100% | 100% | 21.1 s | €15.61 | met |
| Mistral-Large-3 | 0.96 | 0.58 | 0% | 98% | 100% | 30.8 s | €14.61 | met |
| gpt-oss-120b | 0.79 | 1.00 | 0% | 86% | 100% | 9.9 s | €16.94 | missed |

## Allocation, Order Drafting and Scheduling agents (complete filings)

| Model | Allocation explanations correct | Drafts | Golden facts covered | Consistent | Citations valid | Template | First draft passed | Scheduling proposals correct | P95 drafting | Drafting cost a case |
|---|---|---|---|---|---|---|---|---|---|---|
| gpt-6-astra | 100% | 20/20 | 100% | 100% | 100% | 100% | 95% | 100% | 44.0 s | €0.0117 |
| gpt-6.1-sol | 100% | 20/20 | 100% | 100% | 100% | 100% | 100% | 100% | 34.4 s | €0.0107 |
| Mistral-Large-3 | 100% | 20/20 | 90% | 100% | 100% | 100% | 80% | 100% | 79.0 s | €0.0162 |
| gpt-oss-120b | 5% | 19/20 | 90% | 95% | 100% | 100% | 79% | 84% | 79.3 s | €0.0214 |

## Translation engines (working copies into Lithuanian)

| Engine | Filings | Glossary terms used | Working copies withheld | Engine failures | P95 a filing |
|---|---|---|---|---|---|
| azure-ai-translator-3.0 | 60 | 100% of 159 | 0 | 0 | 7.3 s |
| model:gpt-6-astra | 60 | 100% of 159 | 0 | 0 | 24.2 s |
| model:gpt-6.1-sol | 60 | 100% of 159 | 0 | 0 | 23.5 s |
| model:Mistral-Large-3 | 60 | 82% of 131 | 0 | 10 | 13.0 s |
| model:gpt-oss-120b | 60 | 100% of 159 | 0 | 0 | 12.8 s |
