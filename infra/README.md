---
description: Provision the supervised demo, select the model pair and verify the deployment.
ms.date: 2026-12-17
---

# Infrastructure

`azd up` deploys the accelerator to one resource group in Sweden Central, and `azd down` removes it. Every service is
reached with Microsoft Entra ID: no account keys, no connection strings with secrets in the app's configuration.

## What is deployed

| Resource | Purpose | Decision |
|---|---|---|
| Container App `ca-console-*`, one replica, with a user-assigned managed identity | The oversight console and the supervisor workflow; Entra sign-in in front of it (Easy Auth), `/healthz` open | ADR-011 |
| AI Services account `ais-*`, local auth disabled | EU Data Zone: Mistral Large 4 (preview) leads, GPT-6.3 Astra reviews orders, `Decision-1` answers bounded questions. Azure AI Translator handles working copies. | ADR-007, ADR-008, ADR-009, ADR-013 |
| Log Analytics and Application Insights, local auth disabled | One trace per case; the console publishes with its identity | ADR-010, tier 1 |
| Container Registry `cr*`, admin user off | The console image, built remotely by azd | ADR-002 |
| Storage account `st*`, shared keys and public network access off | The append-only files of the state directory (`core/statefs.py`): the audit trails, the governance trail and the ledger, as append blobs in container `audit-log`, whose time-based immutability policy allows appends only. Container `state` held the other files until Cosmos DB took them over | ADR-001, ADR-010 |
| Cosmos DB account `cosmos-*`, serverless, local auth and public network access off | Every other file of the state directory, one item per file: case records, outboxes, runs, journals, checkpoints (plain JSON, never pickle), the court clock and the bookings. The console's identity has a data-plane role on that one container | ADR-001, ADR-002 |
| Service Bus namespace `sb-*`, Basic, local auth off | Time limits as scheduled messages on `time-limits`, received by the console when they fall; each committed run's notices on `notices`, the stand-in for e-delivery (`core/messaging.py`). Basic has no private endpoint | ADR-001 |
| Azure Confidential Ledger `acl-*`, only with `GCA_DEPLOY_LEDGER=true` | Anchors: every ledger entry, and each case's audit head after every write (`core/anchors.py`, `gca anchors`). About $0.149 an hour while it exists, so the demonstration creates it to verify anchoring and then deletes it | ADR-004, ADR-010 |
| Key Vault `kv-*`, RBAC, public network access off | Secrets the console reads with its identity when it starts (`core/vault.py`): the Application Insights connection string. The platform's Key Vault references cannot reach a vault that takes no public traffic | ADR-002 |
| Virtual network, three private endpoints and three private DNS zones | The subscription keeps storage and Key Vault off the public network, so the Container Apps environment joins a virtual network and reaches them, and Cosmos DB, privately | ADR-009 |
| Policy assignment *Allowed locations* | Resources in this group may only be created in EU regions | ADR-009 |

The rule authority's public key is set in the app's configuration (`GCA_RULES_AUTHORITY`) from the repository at deploy
time, so the image alone cannot change which rule pack it trusts (ADR-012).

## Select a demo pair

The [paired evaluation](../evals/results/bakeoff-2026-12-17/report.md) compared three configurations.
`GCA_MODEL_PAIR` selects both roles together. Each generative deployment has 50,000 tokens/minute and 50
requests/minute. This is a rate limit, not prepaid throughput. Check quota and model availability before provisioning.

| Setting              | Lead                     | Draft critic             |
| -------------------- | ------------------------ | ------------------------ |
| `mistral4` (default) | `mistral-large-4-latest` | `gpt-6.3-astra`          |
| `astra`              | `gpt-6.3-astra`          | `mistral-large-4-latest` |
| `sol` (rollback)     | `gpt-6.1-sol`            | `Mistral-Large-3`        |

Set `azd env set GCA_MODEL_PAIR sol` before `azd provision` to roll back both roles. Set it to `mistral4`
to return. Provisioning can create a new console revision. Keep the state prefix unchanged and use fresh
synthetic matters for comparison. The baseline does not require the preview pair on a fresh deployment.
Selecting `sol` does not delete previously deployed models. Both new pairs use a preview deployment that
can follow a new default version. Recheck the version and repeat the evaluation before relying on the results.

## Deploy

```powershell
# azd signs in through the Azure CLI. Keep its settings in the repository if your azd login is another tenant.
$env:AZD_CONFIG_DIR = "$PWD\.azure\azd-config"
azd config set auth.useAzCliAuth true
az login --tenant <tenant>
azd up          # asks for an environment name and the subscription; the region defaults to swedencentral
```

The post-provision hook registers a Microsoft Entra app for sign-in, assigns you to it, and turns on Container Apps
authentication. Only assigned users get in. The console's URL is in `azd env get-values` as `CONSOLE_URL`;
`scripts/demo-azure.ps1` opens it ([Demonstrate](#demonstrate)).

To anchor in Azure Confidential Ledger as well, create the ledger, then anchor what was written before it existed:

```powershell
azd env set GCA_DEPLOY_LEDGER true
azd up
az containerapp exec -g <group> -n <app> --command "gca --state /data anchors backfill"
az containerapp exec -g <group> -n <app> --command "gca --state /data anchors verify --receipt"
```

To stop paying for it, delete it and provision again, so the console stops anchoring:
`az confidentialledger delete -g <group> -n <ledger> --yes`, `azd env set GCA_DEPLOY_LEDGER false`, `azd provision`.

To check the deployment from inside the container, for example a case run through the CLI against the deployed state:

```powershell
$env:PYTHONIOENCODING = "utf-8"
az containerapp exec -g <group> -n <app> --command "gca --state /data run scenarios/eu-payment-order/data/filings/EPO-2026-0001.json --model azure_openai"
```

`/data` is mounted on Blob Storage by the runtime when `GCA_STATE_BLOB_URL` is set, so what a command writes there is
what the console reads, and it survives restarts. Commands run there also trace: with Application Insights configured,
every `gca` command adds its spans to the case's trace, as the console does.

## Demonstrate

```powershell
.\scripts\demo-azure.ps1                    # checks the console and its model, then opens it in the browser
.\scripts\demo-azure.ps1 -Reset             # a new, empty session
.\scripts\demo-azure.ps1 -Session default   # back to an earlier session: default, or a name that -Reset printed
```

The script reads `CONSOLE_URL`, the resource group and the app's name from the azd environment (`-Environment` names
another), and asks the console's open `/healthz` whether its model is ready. Nothing runs on your machine. The walkthrough
is [docs/demo-walkthrough.md](../docs/demo-walkthrough.md).

- **Sessions.** A session is a prefix on every blob and every Cosmos DB item (`GCA_STATE_BLOB_PREFIX`, read by
  `core/statefs.py`), so a new one starts empty: no cases, the court clock at today, a ledger of its own. `-Reset` and
  `-Session` change the app's setting with `az containerapp update`, which starts a new revision; the script waits for
  it, and restarts it once if it stays *Activating* (see Troubleshooting). The script also keeps the session in the
  azd environment as `GCA_STATE_PREFIX`, which the template passes on, so a later `azd up` or `azd provision` stays on
  it; `default`, or nothing, is the session `azd up` started with. Nothing is deleted: the earlier sessions, audit
  trails included, stay in storage until `azd down`. Trace IDs and anchor collections carry the session's name too.
- **Sign-in for others.** Only assigned accounts get in. Add people in Microsoft Entra ID, under *Enterprise
  applications*, `gca-console-<environment>`, *Users and groups*. *Acting as* then chooses the court role they
  demonstrate.
- **Traces.** The console draws a case's trace page from a file on the container's own disk, so the page shows the runs
  since the console last started, such as after a session switch. Application Insights has every run, each case as one
  end-to-end transaction.
- **Cost.** The deployment is billed for as long as it exists, used or not: the console keeps one replica running, and
  the private endpoints, the registry and Log Analytics are billed by time. Remove it when the demonstrations are over
  (below).

## Evidence

`scripts/azure_inventory.ps1` records where a deployment runs and how its services are reached:
- each resource's region and its network and authentication settings;
- the model deployments and their SKUs;
- the audit-log container's immutability policy;
- the compliance state of the EU-only location policy.

It removes subscription IDs, so the output can be committed. This is the evidence for data residency,
which a unit test cannot give.

```powershell
az policy state trigger-scan -g <group>     # once, if the policy was assigned minutes ago
.\scripts\azure_inventory.ps1 -ResourceGroup <group> -Out evals\results\<date>-azure-inventory.json
```

The [17 December 2026 inventory](../evals/results/2026-12-17-azure-inventory.json) records all five deployments
as `DataZoneStandard`. The location policy evaluated 29 resources and found no non-compliance. This checks
resource location, not the supplier chain, legal terms or whether processing stays within Lithuania.

The earlier run on 6 Nov 2026 is in [`evals/results/2026-11-06-azure-inventory.json`](../evals/results/2026-11-06-azure-inventory.json),
taken after Cosmos DB and Service Bus were added and the ledger deleted:
- 28 resources, all in Sweden Central except seven global ones: three private DNS zones and their links, and the Smart
  Detection action group that Application Insights creates;
- the three models on DataZoneStandard;
- storage, Key Vault and Cosmos DB closed to the public network; no shared keys on storage;
- local authentication off for the AI Services account, Application Insights, Cosmos DB and Service Bus; Service Bus
  (Basic) is reachable publicly, with Microsoft Entra ID only;
- no resource out of compliance with the location policy (28 evaluated).

The same day, from inside the console's container:
- appending to a blob in `audit-log` worked;
- deleting it, recreating it and overwriting it were each refused with `409 BlobImmutableDueToPolicy`;
- **all three paths ran on the deployed state:** EPO-2026-0001 to *Enforceable*, EPO-2026-0002 to *Rejected* and
  EPO-2026-1001 (a DL-14 filing in Latvian) to *JudicialProceedings*, after the law firms' agents agreed a hearing in
  round 2. Every audit chain verified, both draws' drand signatures checked, and each case is one trace in
  Application Insights;
- **Cosmos DB:** 74 files moved from Blob Storage, their 62 checkpoints re-encoded from pickle to JSON, and no item
  holds pickled data. A new matter (EPO-2026-0006) waited at the registrar gate and resumed twice from new-format
  checkpoints, with pickle refused. The account resolved to the private endpoint (10.60.2.6);
- **Confidential Ledger:** audit heads and ledger entries were anchored as they were written, and
  `gca anchors backfill` anchored what came before. All five cases and all ten ledger entries matched their anchors,
  and a receipt verified against the ledger's certificate. The ledger was then deleted, as it costs about $0.149 an
  hour;
- **Service Bus:** approving a Form B put the notice on `notices`, keyed by its idempotency key, and scheduled the time
  limit for the moment its deadline falls in real time. To see delivery without waiting a month, the court clock was
  moved past the deadline without its own sweep and the time limit placed for at once: the console received it within
  seconds and the matter moved to *Form D drafted*.

**Acceptance, 6 Nov 2026:** `azd up` from nothing, the happy path, and `azd down`, in new azd environments:
- **First run.** `azd up` into a new resource group built every resource in 12 min 24 s, but the console never became
  ready: its ingress still targeted the placeholder image's port. The post-deploy hook now fixes that.
- **The happy path, on that environment.** EPO-2026-0001 ran to *Enforceable*: the rule pack checked against
  deployment configuration, a drand draw with its BLS signature verified, Form E drafted and signed, the opposition
  time limit scheduled on Service Bus, and Form G signed. The audit chain verified, with 37 events.
- **Removal.** `azd down --purge` took 29 min 41 s. It deleted the group and purged the Key Vault, the AI account and
  the workspace, the pre-down hook deleted the app registration, and the model quota was released.
- **Second run.** `azd up` into another new environment took 13 min 6 s, with the hook. The console was ready with no
  manual step, sent a browser to Entra sign-in, and lodged a matter through to its draw. It was then removed the same
  way.

**Sessions, 7 Nov 2026,** on the demonstration environment, which held five cases with the court clock 92 days ahead:
- `scripts/demo-azure.ps1 -Reset` started `session-20261107-2024` in 68 s: an empty queue and the clock at today;
- `azd provision` then kept that session, with no new revision;
- `-Session default` brought back the five cases and the clock 92 days ahead, in 61 s.

## Remove

```powershell
azd down --purge
```

The pre-down hook removes the audit-log container's immutability policy first: it is unlocked and one day long in the
demonstration, so the group can be deleted at once. A production deployment locks the policy for the retention period
the law requires, and then nothing deletes the audit trails before it ends. `--purge` also purges the soft-deleted Key
Vault, so the next `azd up` can reuse its name. A Confidential Ledger, if one was created, goes with the group. The hook
also deletes the console's sign-in app registration, which lives in Microsoft Entra ID, outside the group.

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
| A new revision stays *Activating*: its replica shows *NotRunning* with no containers, and the old revision keeps the traffic | Seen once, for 14 minutes, with no event in the logs. `az containerapp revision restart --revision <new revision>` brought it up within five minutes |
| After the first `azd up` in a new environment, the console's container runs but never becomes ready, and restarts | The app was created with a placeholder image on port 80, and `azd deploy` changes only the image. The post-deploy hook points the ingress at port 8000; by hand: `az containerapp ingress update --target-port 8000`. Found by the acceptance run on 6 Nov 2026 |
| Creating the ledger fails with *AadBasedSecurityPrincipals ... must contain at least one administrator* | A Confidential Ledger needs an administrator. The template makes the person deploying the administrator and the console's identity a contributor, or the console's identity the administrator when no person is known |

## Designed, not deployed

| Item | Why not yet | Decision |
|---|---|---|
| One Container App and managed identity per agent, with capability tokens | The agents run in the supervisor's process, and the policy middleware enforces their tools. Identities for agents that share a process would isolate nothing. A tool server that read committed state would also miss what the run in progress has staged, such as a filing being lodged, because a run commits only at its end (ADR-001). Layer 5 needs each agent in its own process, given a task envelope by the supervisor for each step | ADR-002, ADR-003 |
| Service Bus Premium | Basic has the queues and scheduled messages the workflow needs, reached with Entra ID only. A private endpoint needs Premium, at about $677 a month | ADR-001, ADR-009 |
| More than one replica | Runs of a matter are serialised in one process; several replicas need the version check at commit to be atomic in the store (an ETag condition on the record, or a Cosmos DB transactional batch per run) | ADR-001 |
