# Infrastructure

`azd up` deploys the accelerator to one resource group in Sweden Central, and `azd down` removes it. Every service is
reached with Microsoft Entra ID: no account keys, no connection strings with secrets in the app's configuration.

## What is deployed

| Resource | Purpose | Decision |
|---|---|---|
| Container App `ca-console-*`, one replica, with a user-assigned managed identity | The oversight console and the supervisor workflow; Entra sign-in in front of it (Easy Auth), `/healthz` open | WP-03, ADR-011 |
| AI Services account `ais-*`, local auth disabled | EU Data Zone deployments: gpt-6-astra (the agents), Microsoft-Decision-1 (calibrated decisions), Mistral-Large-3 (the critic, another model family) | ADR-007, ADR-008, ADR-009, ADR-013 |
| Log Analytics and Application Insights, local auth disabled | One trace per case; the console publishes with its identity | WP-02, WP-03 |
| Container Registry `cr*`, admin user off | The console image, built remotely by azd | WP-03 |
| Storage account `st*`, shared keys and public network access off | The state directory (`core/statefs.py`): case records, checkpoints, runs and the court's files in container `state`; the audit trails, the governance trail and the ledger as append blobs in container `audit-log`, whose time-based immutability policy allows appends only | WP-10, ADR-001, ADR-010 |
| Key Vault `kv-*`, RBAC, public network access off | Secrets the console reads with its identity: the Application Insights connection string | WP-10, ADR-002 |
| Virtual network, two private endpoints and two private DNS zones | The subscription keeps storage and Key Vault off the public network, so the Container Apps environment joins a virtual network and reaches them privately | WP-10, ADR-009 |
| Policy assignment *Allowed locations* | Resources in this group may only be created in EU regions | ADR-009 |

The rule authority's public key is set in the app's configuration (`GCA_RULES_AUTHORITY`) from the repository at deploy
time, so the image alone cannot change which rule pack it trusts (ADR-012).

## Deploy

```powershell
# azd signs in through the Azure CLI. Keep its settings in the repository if your azd login is another tenant.
$env:AZD_CONFIG_DIR = "$PWD\.azure\azd-config"
azd config set auth.useAzCliAuth true
az login --tenant <tenant>
azd up          # asks for an environment name and the subscription; the region defaults to swedencentral
```

The post-provision hook registers a Microsoft Entra app for sign-in, assigns you to it, and turns on Container Apps
authentication. Only assigned users get in. The console's URL is in `azd env get-values` as `CONSOLE_URL`.

To check the deployment from inside the container, for example a case run through the CLI against the deployed state:

```powershell
$env:PYTHONIOENCODING = "utf-8"
az containerapp exec -g <group> -n <app> --command "gca --state /data run scenarios/eu-payment-order/data/filings/EPO-2026-0001.json --model azure_openai"
```

`/data` is mounted on Blob Storage by the runtime when `GCA_STATE_BLOB_URL` is set, so what a command writes there is
what the console reads, and it survives restarts.

## Remove

```powershell
azd down --purge
```

The pre-down hook removes the audit-log container's immutability policy first: it is unlocked and one day long in the
demonstration, so the group can be deleted at once. A production deployment locks the policy for the retention period
the law requires, and then nothing deletes the audit trails before it ends. `--purge` also purges the soft-deleted Key
Vault, so the next `azd up` can reuse its name.

## Designed, not deployed

| Item | Why not yet | Decision |
|---|---|---|
| One Container App and managed identity per agent, with capability tokens | The agents run in the supervisor's process, and the policy middleware enforces their tools. Separate apps add a network hop per tool call and an identity per agent; the tests show the middleware's enforcement, not network isolation between agents | ADR-002, ADR-003 |
| Azure Service Bus for timers and the outbox | Time limits fire from the court clock (`gca tick`, the console); the outbox is written in the same commit as the case, ready for a dispatcher | ADR-001 |
| Cosmos DB for case records and checkpoints | Blob Storage holds the state directory unchanged; Cosmos DB's partition transactions would replace the journal (`core/runs.py`) one for one | ADR-001, ADR-002 |
| Azure Confidential Ledger for draws and audit heads | The ledger is a hash-chained file in the append-only container; its price is not in the retail price list [verify before creating one] | ADR-004, ADR-010 |
| More than one replica | Runs of a matter are serialised in one process; several replicas need the version check at commit to be atomic in the store (an ETag condition) | ADR-001 |
