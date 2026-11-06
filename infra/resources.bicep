// Everything inside the resource group (WP-03). See main.bicep.
param location string
param tags object
param principalId string
param consoleImageName string

var token = toLower(uniqueString(subscription().id, resourceGroup().id, location))
var placeholder = empty(consoleImageName)

// Built-in role definitions, granted to the console's identity only where it needs them.
var roles = {
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  aiUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
  metricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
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
resource generative 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'gpt-6-astra'
  sku: {
    name: 'DataZoneStandard'
    capacity: 50
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6-astra'
      version: '2026-09-03'
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}

resource decision 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'Decision-1'
  dependsOn: [
    generative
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

// The critic comes from another model family (ADR-007, ADR-008). grok-4.7 has no EU Data Zone option; Mistral does.
resource critic 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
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

// Case state lives in the container's /data until WP-10 moves it to Cosmos DB and immutable Blob Storage, reached with
// the managed identity. An Azure Files mount would need the storage account key, and this deployment uses no keys.

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${token}'
  location: location
  tags: tags
  properties: {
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

// One replica: until WP-10, case state is in files, and files have one writer.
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
    critic
  ]
  properties: {
    managedEnvironmentId: environment.id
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
      secrets: [
        {
          name: 'appinsights'
          value: insights.properties.ConnectionString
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
          env: [
            { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
            { name: 'GCA_AZURE_OPENAI_BASE_URL', value: 'https://${ai.properties.customSubDomainName}.services.ai.azure.com/openai/v1' }
            { name: 'GCA_AZURE_OPENAI_MODEL', value: generative.name }
            { name: 'GCA_CRITIC_MODEL', value: critic.name }
            { name: 'GCA_DECISION_MODEL', value: decision.name }
            { name: 'GCA_ENTROPY_SOURCE', value: 'drand' }
            { name: 'GCA_AUTONOMY_PROFILE', value: 'demonstration' }
            { name: 'GCA_SIGN_IN', value: 'easyauth' }
            { name: 'GCA_TELEMETRY_ENTRA', value: '1' }
            { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', secretRef: 'appinsights' }
          ]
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
output generativeDeployment string = generative.name
output criticDeployment string = critic.name
output decisionDeployment string = decision.name
output insightsName string = insights.name
output identityClientId string = identity.properties.clientId
