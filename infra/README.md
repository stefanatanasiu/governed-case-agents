# Infrastructure (planned)

v0.1 runs locally and needs no Azure resources. The deployment planned for `azd up` follows the capstone ADRs:

| Resource | Purpose | Decision |
|---|---|---|
| Azure Container Apps: one app and one managed identity per agent, plus the supervisor runner and the oversight console | Hosting with queue-driven scaling and scale to zero; images portable to AKS on Azure Local | ADR-002, ADR-009 |
| Microsoft Foundry project with model deployments in an EU region | Models for the agents | ADR-008, ADR-009 |
| Azure Service Bus (sessions) | Per-matter messaging and timers | ADR-001 |
| Azure Cosmos DB | Checkpoints, case records (mock LITEKO) | ADR-001 |
| Azure Blob Storage with immutability (WORM) | Audit trail, filings | ADR-010 |
| Azure Confidential Ledger | Allocation commitments and audit anchors [verify EU-region availability] | ADR-004, ADR-010 |
| Azure Key Vault, private endpoints, Azure Monitor and Application Insights | Secrets, network isolation, telemetry | ADR-002, ADR-009 |

Bicep modules and `azure.yaml` will land here with the first deployed slice.
