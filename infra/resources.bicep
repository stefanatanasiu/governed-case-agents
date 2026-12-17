// Everything inside the resource group. See main.bicep.
param location string
param tags object
param principalId string
param consoleImageName string

@description('Anchor audit heads and ledger entries in Azure Confidential Ledger (ADR-010, tier 3): "true" or "false". It costs about $0.149 an hour while it exists.')
param deployLedger string = 'false'

@description('The demonstration session: a prefix for every name in the state storage. Empty or "default" is the default session.')
param statePrefix string = ''

param modelPair 'mistral4' | 'astra' | 'sol'

var token = toLower(uniqueString(subscription().id, resourceGroup().id, location))
var placeholder = empty(consoleImageName)
var ledgerOn = toLower(deployLedger) == 'true'
var sessionPrefix = toLower(statePrefix) == 'default' ? '' : statePrefix

// Built-in role definitions, granted to the console's identity only where it needs them.
var roles = {
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  aiUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
  metricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
  blobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  secretsUser: '4633458b-17de-408a-b874-0445c86b69e6'
  busSender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  busReceiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
}

// The EU regions the deployment may use (ADR-009). Resources whose location is 'global', such as DNS zones, are exempt.
var euRegions = [
  'swedencentral'
  'swedensouth'
  'westeurope'
  'northeurope'
  'francecentral'
  'francesouth'
  'germanywestcentral'
  'germanynorth'
  'italynorth'
  'polandcentral'
  'spaincentral'
]

resource euOnly 'Microsoft.Authorization/policyAssignments@2024-04-01' = {
  name: 'eu-only-${token}'
  properties: {
    displayName: 'Allowed locations: EU regions only (ADR-009)'
    policyDefinitionId: tenantResourceId('Microsoft.Authorization/policyDefinitions', 'e56962a6-4747-49cd-b67b-bf8b01975c4c')
    parameters: {
      listOfAllowedLocations: {
        value: euRegions
      }
    }
  }
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${token}'
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
  }
}

// Ingestion takes Microsoft Entra tokens only: the console's identity publishes with its role, not a key.
resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-${token}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
    DisableLocalAuth: true
  }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-console-${token}'
  location: location
  tags: tags
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'cr${token}'
  location: location
  tags: tags
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
  }
}

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, identity.id, roles.acrPull)
  scope: registry
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}

resource metricsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(insights.id, identity.id, roles.metricsPublisher)
  scope: insights
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.metricsPublisher)
  }
}

// The models: an AI Services account with EU Data Zone deployments, reached with Microsoft Entra ID only.
resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'ais-${token}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  properties: {
    customSubDomainName: 'ais-${token}'
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

// Deployments on one account are created one after another: the service refuses concurrent changes.
// Keep the Sol / Large 3 baseline available for rollback, even when the preview is not available.
resource sol 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'gpt-6.1-sol'
  sku: {
    name: 'DataZoneStandard'
    capacity: 50
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.1-sol'
      version: '2026-09-29'
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}

resource decision 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'Decision-1'
  dependsOn: [
    sol
  ]
  sku: {
    name: 'DataZoneStandard'
    capacity: 200
  }
  properties: {
    model: {
      format: 'Microsoft'
      name: 'Microsoft-Decision-1'
      version: '1'
    }
  }
}

resource large3 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'Mistral-Large-3'
  dependsOn: [
    decision
  ]
  sku: {
    name: 'DataZoneStandard'
    capacity: 50
  }
  properties: {
    model: {
      format: 'Mistral AI'
      name: 'Mistral-Large-3'
      version: '1'
    }
  }
}

var large4Name = 'mistral-large-4-latest'
var astraName = 'gpt-6.3-astra'

resource large4 'Microsoft.CognitiveServices/accounts/deployments@2026-11-01' = if (modelPair != 'sol') {
  parent: ai
  name: large4Name
  dependsOn: [
    large3
  ]
  sku: {
    name: 'DataZoneStandard'
    capacity: 50
  }
  properties: {
    model: {
      format: 'Mistral AI'
      name: large4Name
      version: '1'
    }
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
  }
}

resource astra 'Microsoft.CognitiveServices/accounts/deployments@2026-11-01' = if (modelPair != 'sol') {
  parent: ai
  name: astraName
  dependsOn: [
    large4
  ]
  sku: {
    name: 'DataZoneStandard'
    capacity: 50
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: astraName
      version: '2026-12-11'
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}

var pairs = {
  mistral4: { lead: large4Name, critic: astraName }
  astra: { lead: astraName, critic: large4Name }
  sol: { lead: sol.name, critic: large3.name }
}
var selected = pairs[modelPair]

resource consoleOpenAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ai.id, identity.id, roles.openAiUser)
  scope: ai
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.openAiUser)
  }
}

// Azure AI User covers the decision API and the translator as well as the models.
resource consoleAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ai.id, identity.id, roles.aiUser)
  scope: ai
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.aiUser)
  }
}

resource deployerAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(principalId)) {
  name: guid(ai.id, principalId, roles.aiUser)
  scope: ai
  properties: {
    principalId: principalId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.aiUser)
  }
}

resource deployerOpenAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(principalId)) {
  name: guid(ai.id, principalId, roles.openAiUser)
  scope: ai
  properties: {
    principalId: principalId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.openAiUser)
  }
}

// The network. The subscription keeps storage accounts and key vaults off the public network, so the console
// reaches them over private endpoints from a virtual network its Container Apps environment joins.
resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-${token}'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        '10.60.0.0/16'
      ]
    }
    subnets: [
      {
        name: 'apps-env'
        properties: {
          addressPrefix: '10.60.4.0/23'
          delegations: [
            {
              name: 'apps'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
      {
        name: 'endpoints'
        properties: {
          addressPrefix: '10.60.2.0/24'
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
    ]
  }
}

var endpointSubnet = '${vnet.id}/subnets/endpoints'
var zones = {
  blob: 'privatelink.blob.${environment().suffixes.storage}'
  vault: 'privatelink.vaultcore.azure.net'
}

resource blobZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: zones.blob
  location: 'global'
  tags: tags
}

resource vaultZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: zones.vault
  location: 'global'
  tags: tags
}

resource blobZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: blobZone
  name: 'vnet-${token}'
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}

resource vaultZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: vaultZone
  name: 'vnet-${token}'
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}

// Case state: the state directory in Blob Storage (core/statefs.py), reached with the managed identity only.
// Case records, checkpoints and runs go in 'state'. The audit trails and the ledger go in 'audit-log', as append blobs
// under a time-based immutability policy that allows appends only: nothing written there can be changed or deleted
// while the policy holds. It is unlocked and one day long for the demonstration; production locks it for years.
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'st${token}'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    allowSharedKeyAccess: false
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: 'Disabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource stateContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'state'
  properties: {
    publicAccess: 'None'
  }
}

resource logContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'audit-log'
  properties: {
    publicAccess: 'None'
  }
}

resource logRetention 'Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023-05-01' = {
  parent: logContainer
  name: 'default'
  properties: {
    immutabilityPeriodSinceCreationInDays: 1
    allowProtectedAppendWrites: true
  }
}

resource blobEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-blob-${token}'
  location: location
  tags: tags
  properties: {
    subnet: {
      id: endpointSubnet
    }
    privateLinkServiceConnections: [
      {
        name: 'blob'
        properties: {
          privateLinkServiceId: storage.id
          groupIds: [
            'blob'
          ]
        }
      }
    ]
  }
}

resource blobEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: blobEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'blob'
        properties: {
          privateDnsZoneId: blobZone.id
        }
      }
    ]
  }
}

resource blobAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, identity.id, roles.blobDataContributor)
  scope: storage
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobDataContributor)
  }
}

// Case records, runs, journals and checkpoints (ADR-001, ADR-002): a serverless Cosmos DB account with one
// container, one item per file and a partition per kind of file (core/statefs.py, CosmosBackend). Microsoft Entra ID
// only, and private. The audit trails and the ledger stay append blobs in 'audit-log' above, under the immutability
// policy that Cosmos DB has no equivalent of.
resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: 'cosmos-${token}'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    locations: [
      {
        locationName: location
        failoverPriority: 0
        isZoneRedundant: false
      }
    ]
    capabilities: [
      {
        name: 'EnableServerless'
      }
    ]
    consistencyPolicy: {
      defaultConsistencyLevel: 'Session'
    }
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    publicNetworkAccess: 'Disabled'
    minimalTlsVersion: 'Tls12'
  }
}

resource cosmosDatabase 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: cosmos
  name: 'gca'
  properties: {
    resource: {
      id: 'gca'
    }
  }
}

resource cosmosState 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: cosmosDatabase
  name: 'state'
  properties: {
    resource: {
      id: 'state'
      partitionKey: {
        paths: [
          '/pk'
        ]
        kind: 'Hash'
      }
    }
  }
}

// Data-plane access for the console's identity, on this one container: Cosmos DB Built-in Data Contributor.
resource cosmosAccess 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: cosmos
  name: guid(cosmos.id, identity.id, 'data-contributor')
  properties: {
    principalId: identity.properties.principalId
    roleDefinitionId: '${cosmos.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002'
    scope: '${cosmos.id}/dbs/${cosmosDatabase.name}/colls/${cosmosState.name}'
  }
}

resource cosmosZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.documents.azure.com'
  location: 'global'
  tags: tags
}

resource cosmosZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: cosmosZone
  name: 'vnet-${token}'
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}

resource cosmosEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-cosmos-${token}'
  location: location
  tags: tags
  properties: {
    subnet: {
      id: endpointSubnet
    }
    privateLinkServiceConnections: [
      {
        name: 'cosmos'
        properties: {
          privateLinkServiceId: cosmos.id
          groupIds: [
            'Sql'
          ]
        }
      }
    ]
  }
}

resource cosmosEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: cosmosEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'cosmos'
        properties: {
          privateDnsZoneId: cosmosZone.id
        }
      }
    ]
  }
}

// Secrets: the console reads them from Key Vault with its managed identity when it starts, never from its
// configuration.
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: 'kv-${token}'
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    softDeleteRetentionInDays: 7
    publicNetworkAccess: 'Disabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
    }
  }
}

resource insightsSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'appinsights-connection-string'
  properties: {
    value: insights.properties.ConnectionString
  }
}

resource vaultEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-vault-${token}'
  location: location
  tags: tags
  properties: {
    subnet: {
      id: endpointSubnet
    }
    privateLinkServiceConnections: [
      {
        name: 'vault'
        properties: {
          privateLinkServiceId: vault.id
          groupIds: [
            'vault'
          ]
        }
      }
    ]
  }
}

resource vaultEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: vaultEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'vault'
        properties: {
          privateDnsZoneId: vaultZone.id
        }
      }
    ]
  }
}

resource secretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, identity.id, roles.secretsUser)
  scope: vault
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.secretsUser)
  }
}

// Anchors (ADR-010, tier 3; core/anchors.py): every local ledger entry and each case's audit head after every run,
// in a ledger that runs in trusted execution environments outside the operators' reach. The console's identity
// writes and reads; the person deploying administers it (a ledger needs an administrator). Created only when
// deployLedger is "true".
resource anchorLedger 'Microsoft.ConfidentialLedger/ledgers@2022-05-13' = if (ledgerOn) {
  name: 'acl-${token}'
  location: location
  tags: tags
  properties: {
    ledgerType: 'Public'
    aadBasedSecurityPrincipals: empty(principalId) ? [
      {
        principalId: identity.properties.principalId
        tenantId: subscription().tenantId
        ledgerRoleName: 'Administrator'
      }
    ] : [
      {
        principalId: principalId
        tenantId: subscription().tenantId
        ledgerRoleName: 'Administrator'
      }
      {
        principalId: identity.properties.principalId
        tenantId: subscription().tenantId
        ledgerRoleName: 'Contributor'
      }
    ]
  }
}

// Time limits and notices (ADR-001; core/messaging.py): a Basic namespace, Microsoft Entra ID only. Basic has
// queues and scheduled messages but no private endpoints, which need Premium; the subscription allows public access
// to Service Bus, and nothing here accepts a key. A message lives at most 14 days once enqueued.
resource bus 'Microsoft.ServiceBus/namespaces@2024-01-01' = {
  name: 'sb-${token}'
  location: location
  tags: tags
  sku: {
    name: 'Basic'
    tier: 'Basic'
  }
  properties: {
    disableLocalAuth: true
    minimumTlsVersion: '1.2'
    publicNetworkAccess: 'Enabled'
  }
}

resource timeLimitsQueue 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'time-limits'
  properties: {
    lockDuration: 'PT1M'
    maxDeliveryCount: 10
    defaultMessageTimeToLive: 'P14D'
  }
}

resource noticesQueue 'Microsoft.ServiceBus/namespaces/queues@2024-01-01' = {
  parent: bus
  name: 'notices'
  properties: {
    lockDuration: 'PT1M'
    maxDeliveryCount: 10
    defaultMessageTimeToLive: 'P14D'
  }
}

resource busSend 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(bus.id, identity.id, roles.busSender)
  scope: bus
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.busSender)
  }
}

resource busReceive 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(bus.id, identity.id, roles.busReceiver)
  scope: bus
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.busReceiver)
  }
}

// The Container Apps environment joins the virtual network, so the console resolves the private endpoints.
resource appEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-vnet-${token}'
  location: location
  tags: tags
  dependsOn: [
    blobZoneLink
    vaultZoneLink
    cosmosZoneLink
  ]
  properties: {
    vnetConfiguration: {
      infrastructureSubnetId: '${vnet.id}/subnets/apps-env'
      internal: false
    }
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

// One replica: runs of a matter are serialised in the process, and the state directory has one writer.
resource console 'Microsoft.App/containerApps@2025-07-01' = {
  name: 'ca-console-${token}'
  location: location
  tags: union(tags, { 'azd-service-name': 'console' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  dependsOn: [
    acrPull
    consoleAi
    consoleOpenAi
    large3
    astra
    blobAccess
    blobEndpointDns
    cosmosAccess
    cosmosEndpointDns
    busSend
    busReceive
    timeLimitsQueue
    noticesQueue
    insightsSecret
    secretsUser
    vaultEndpointDns
    euOnly
  ]
  properties: {
    managedEnvironmentId: appEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: placeholder ? 80 : 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        {
          server: registry.properties.loginServer
          identity: identity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'console'
          image: placeholder ? 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest' : consoleImageName
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
          env: concat([
            { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
            { name: 'GCA_AZURE_OPENAI_BASE_URL', value: 'https://${ai.properties.customSubDomainName}.services.ai.azure.com/openai/v1' }
            { name: 'GCA_AZURE_OPENAI_MODEL', value: selected.lead }
            { name: 'GCA_CRITIC_MODEL', value: selected.critic }
            { name: 'GCA_DECISION_MODEL', value: decision.name }
            { name: 'GCA_ENTROPY_SOURCE', value: 'drand' }
            { name: 'GCA_AUTONOMY_PROFILE', value: 'demonstration' }
            { name: 'GCA_SIGN_IN', value: 'easyauth' }
            { name: 'GCA_TELEMETRY_ENTRA', value: '1' }
            // The app reads its secrets from Key Vault at start, over the private endpoint (core/vault.py): the
            // platform's Key Vault references cannot reach a vault that accepts no public traffic.
            { name: 'GCA_KEY_VAULT_URL', value: vault.properties.vaultUri }
            { name: 'GCA_STATE_BLOB_URL', value: storage.properties.primaryEndpoints.blob }
            // Everything but the append-only files in Cosmos DB (core/statefs.py), and checkpoints never pickled.
            { name: 'GCA_STATE_COSMOS_URL', value: cosmos.properties.documentEndpoint }
            { name: 'GCA_CHECKPOINT_PICKLE', value: 'refuse' }
            // Time limits as scheduled messages, and notices to the parties, through Service Bus (core/messaging.py).
            { name: 'GCA_SERVICE_BUS_NAMESPACE', value: '${bus.name}.servicebus.windows.net' }
            // The rule authority's key from deployment configuration, not from the image (ADR-012).
            { name: 'GCA_RULES_AUTHORITY', value: trim(loadTextContent('../scenarios/eu-payment-order/rules.authority.pub')) }
          ], ledgerOn ? [
            { name: 'GCA_ANCHOR_LEDGER_URL', value: anchorLedger!.properties.ledgerUri }
          ] : [], empty(sessionPrefix) ? [] : [
            // A demonstration session (scripts/demo-azure.ps1): every name in Cosmos DB and Blob Storage gets this
            // prefix, so a new session starts empty and the earlier ones, audit trails included, stay untouched.
            { name: 'GCA_STATE_BLOB_PREFIX', value: sessionPrefix }
          ])
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
}

output registryLoginServer string = registry.properties.loginServer
output consoleName string = console.name
output consoleFqdn string = console.properties.configuration.ingress.fqdn
output openAiBaseUrl string = 'https://${ai.properties.customSubDomainName}.services.ai.azure.com/openai/v1'
output generativeDeployment string = selected.lead
output criticDeployment string = selected.critic
output decisionDeployment string = decision.name
output insightsName string = insights.name
output identityClientId string = identity.properties.clientId
output storageName string = storage.name
output stateBlobUrl string = storage.properties.primaryEndpoints.blob
output stateCosmosUrl string = cosmos.properties.documentEndpoint
output cosmosName string = cosmos.name
output anchorLedgerUrl string = ledgerOn ? anchorLedger!.properties.ledgerUri : ''
output serviceBusNamespace string = '${bus.name}.servicebus.windows.net'
output vaultName string = vault.name
