// Azure deployment of the accelerator: `azd up` creates everything in one resource group, and `azd down`
// removes it. One Container App runs the oversight console and the supervisor workflow under a user-assigned managed
// identity. The models are EU Data Zone deployments in an AI Services account of its own, with local keys disabled.
// Traces go to Application Insights. Nothing uses a key: every service is reached with Microsoft Entra ID.
// It also adds the case state in Blob Storage, with the audit trails and the ledger in an append-only container,
// secrets in Key Vault, both behind private endpoints in a virtual network, and a policy that allows EU regions only.
targetScope = 'subscription'

@minLength(1)
@maxLength(40)
@description('The azd environment name. It names the resource group.')
param environmentName string

@description('Region for every resource. Sweden Central offers EU Data Zone deployments of the models (ADR-009).')
param location string = 'swedencentral'

@description('Object ID of the person deploying. They get access to the models, so they can verify the deployment.')
param principalId string = ''

@description('The console image. azd sets it after the first deploy, so that provisioning again keeps it.')
param consoleImageName string = ''

@description('Create Azure Confidential Ledger and anchor to it: "true" or "false" (ADR-010, tier 3). About $0.149 an hour while it exists.')
param deployLedger string = 'false'

@description('The demonstration session: a prefix for every name in the state storage, such as "session-20261107-2030/". Empty or "default" is the default session. scripts/demo-azure.ps1 sets it.')
param statePrefix string = ''

@description('Supervised demo lead: Mistral Large 4, GPT-6.3 Astra (reversed pair), or GPT-6.1 Sol (baseline).')
param modelPair 'mistral4' | 'astra' | 'sol' = 'mistral4'

var tags = {
  'azd-env-name': environmentName
  workload: 'governed-case-agents'
}

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module resources 'resources.bicep' = {
  name: 'resources'
  scope: rg
  params: {
    location: location
    tags: tags
    principalId: principalId
    consoleImageName: consoleImageName
    deployLedger: deployLedger
    statePrefix: statePrefix
    modelPair: modelPair
  }
}

output AZURE_LOCATION string = location
output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = resources.outputs.registryLoginServer
output CONSOLE_APP_NAME string = resources.outputs.consoleName
output CONSOLE_FQDN string = resources.outputs.consoleFqdn
output CONSOLE_URL string = 'https://${resources.outputs.consoleFqdn}/'
output GCA_AZURE_OPENAI_BASE_URL string = resources.outputs.openAiBaseUrl
output GCA_AZURE_OPENAI_MODEL string = resources.outputs.generativeDeployment
output GCA_CRITIC_MODEL string = resources.outputs.criticDeployment
output GCA_DECISION_MODEL string = resources.outputs.decisionDeployment
output APPLICATIONINSIGHTS_NAME string = resources.outputs.insightsName
output AZURE_STORAGE_ACCOUNT string = resources.outputs.storageName
output GCA_STATE_BLOB_URL string = resources.outputs.stateBlobUrl
output GCA_STATE_COSMOS_URL string = resources.outputs.stateCosmosUrl
output AZURE_COSMOS_ACCOUNT string = resources.outputs.cosmosName
output GCA_ANCHOR_LEDGER_URL string = resources.outputs.anchorLedgerUrl
output GCA_SERVICE_BUS_NAMESPACE string = resources.outputs.serviceBusNamespace
output AZURE_KEY_VAULT_NAME string = resources.outputs.vaultName
