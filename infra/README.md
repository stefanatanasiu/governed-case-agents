# Infrastructure

`azd up` deploys the accelerator to one resource group in Sweden Central, and `azd down` removes it. Every service is
reached with Microsoft Entra ID: no account keys, no connection strings with secrets in the app's configuration.

## What is deployed

| Resource | Purpose | Decision |
|---|---|---|
| Container App `ca-console-*`, one replica, with a user-assigned managed identity | The oversight console and the supervisor workflow; Entra sign-in in front of it (Easy Auth), `/healthz` open | WP-03, ADR-011 |
| AI Services account `ais-*`, local auth disabled | EU Data Zone deployments: gpt-6.1-sol (the agents, chosen by the bake-off), Microsoft-Decision-1 (calibrated decisions), Mistral-Large-3 (the critic, another model family) | ADR-007, ADR-008, ADR-009, ADR-013 |
| Log Analytics and Application Insights, local auth disabled | One trace per case; the console publishes with its identity | WP-02, WP-03 |
| Container Registry `cr*`, admin user off | The console image, built remotely by azd | WP-03 |
| Storage account `st*`, shared keys and public network access off | The state directory (`core/statefs.py`): case records, checkpoints, runs and the court's files in container `state`; the audit trails, the governance trail and the ledger as append blobs in container `audit-log`, whose time-based immutability policy allows appends only | WP-10, ADR-001, ADR-010 |
| Key Vault `kv-*`, RBAC, public network access off | Secrets the console reads with its identity when it starts (`core/vault.py`): the Application Insights connection string. The platform's Key Vault references cannot reach a vault that takes no public traffic | WP-10, ADR-002 |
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
what the console reads, and it survives restarts. Commands run there also trace: with Application Insights configured,
every `gca` command adds its spans to the case's trace, as the console does.

## Evidence

`scripts/azure_inventory.ps1` records where a deployment runs and how its services are reached:
- each resource's region and its network and authentication settings;
- the model deployments and their SKUs;
- the audit-log container's immutability policy;
- the compliance state of the EU-only location policy.

It removes subscription IDs, so the output can be committed. This is the evidence for data residency (threat T-25),
which a unit test cannot give.

```powershell
az policy state trigger-scan -g <group>     # once, if the policy was assigned minutes ago
.\scripts\azure_inventory.ps1 -ResourceGroup <group> -Out evals\results\<date>-azure-inventory.json
```

The run on 6 Nov 2026 is in [`evals/results/2026-11-06-azure-inventory.json`](../evals/results/2026-11-06-azure-inventory.json):
- 22 resources, all in Sweden Central except five global ones: the private DNS zones and their links, and the Smart
  Detection action group that Application Insights creates;
- the three models on DataZoneStandard;
- storage and Key Vault closed to the public network, with no shared keys;
- local authentication off for the AI Services account and Application Insights;
- no resource out of compliance with the location policy.

The same day, from inside the console's container:
- appending to a blob in `audit-log` worked;
- deleting it, recreating it and overwriting it were each refused with `409 BlobImmutableDueToPolicy`.

## Remove

```powershell
azd down --purge
```

The pre-down hook removes the audit-log container's immutability policy first: it is unlocked and one day long in the
demonstration, so the group can be deleted at once. A production deployment locks the policy for the retention period
the law requires, and then nothing deletes the audit trails before it ends. `--purge` also purges the soft-deleted Key
Vault, so the next `azd up` can reuse its name.

## Troubleshooting

What the first deployments ran into, in a subscription that keeps storage and Key Vault off the public network:

| Symptom | Cause and fix |
|---|---|
| The environment fails with *AllowBringYourOwnPublicIpAddress feature not registered* | A VNet-integrated Container Apps environment needs the feature: `az feature register --namespace Microsoft.Network --name AllowBringYourOwnPublicIpAddress`, then `az provider register -n Microsoft.Network` once it shows *Registered* |
| The environment shows *Succeeded*, but no app in it ever gets a revision; its static IP is empty and its `ME_*` resource group has nothing in it | An environment created while that feature was missing stays broken, even after an update. Create a new environment on a fresh subnet; deleting the old one takes about 40 minutes |
| The app hangs without a revision for about 20 minutes, then fails with *Failed to provision revision* and no details | A Key Vault reference in the app's secrets: the platform cannot reach a vault that takes no public traffic. The template has none; the app reads its secrets when it starts (`GCA_KEY_VAULT_URL`, `core/vault.py`) |
| Opening the console returns 401 instead of the sign-in page | Container Apps authentication needs a provider to redirect to; the post-provision hook sets `--redirect-provider azureactivedirectory`. Clients that do not look like a browser still get 401 |
| `az containerapp exec` fails with *UnicodeEncodeError*, or with *429 Too Many Requests* | Set `$env:PYTHONIOENCODING = "utf-8"` and `[Console]::OutputEncoding = [Text.Encoding]::UTF8`. Exec sessions are rate-limited: after a 429, wait the ten minutes the response asks for |
| `az containerapp logs show` fails with *KeyError: 'eventStreamEndpoint'* | Query the workspace instead: tables `ContainerAppConsoleLogs_CL` and `ContainerAppSystemLogs_CL` |

## Designed, not deployed

| Item | Why not yet | Decision |
|---|---|---|
| One Container App and managed identity per agent, with capability tokens | The agents run in the supervisor's process, and the policy middleware enforces their tools. Separate apps add a network hop per tool call and an identity per agent; the tests show the middleware's enforcement, not network isolation between agents | ADR-002, ADR-003 |
| Azure Service Bus for timers and the outbox | Time limits take effect when the court clock passes them (`gca clock`, the console); the outbox is written in the same commit as the case, ready for a dispatcher | ADR-001 |
| Cosmos DB for case records and checkpoints | Blob Storage holds the state directory unchanged; Cosmos DB's partition transactions would replace the journal (`core/runs.py`) one for one | ADR-001, ADR-002 |
| Azure Confidential Ledger for draws and audit heads | The ledger is a hash-chained file in the append-only container; its price is not in the retail price list [verify before creating one] | ADR-004, ADR-010 |
| More than one replica | Runs of a matter are serialised in one process; several replicas need the version check at commit to be atomic in the store (an ETag condition) | ADR-001 |
