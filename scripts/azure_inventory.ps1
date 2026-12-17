<#
.SYNOPSIS
    Writes evidence that a deployment's data stays in the EU: where it runs and how its services are reached.

.DESCRIPTION
    For every resource in the group: its region, and the network and authentication settings that keep data in the
    EU and off the public network (public network access, local or shared-key authentication, RBAC). Also the model
    deployments and their SKUs (DataZoneStandard keeps processing in the EU data zone), the audit-log container's
    immutability policy, and the compliance state of the policies assigned to the group, such as Allowed locations.

    Subscription IDs are removed, so the file can sit in a repository. Run it after `azd up`; a policy assigned
    minutes earlier may not have been evaluated yet (`az policy state trigger-scan -g <group>`).

.PARAMETER ResourceGroup
    The group `azd up` created, such as rg-gca-demo.

.PARAMETER Out
    The JSON file to write. Without it, the JSON goes to the console.

.EXAMPLE
    .\scripts\azure_inventory.ps1 -ResourceGroup rg-gca-demo -Out evals\results\2026-11-06-azure-inventory.json
#>
param(
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [string] $Out
)
$ErrorActionPreference = "Stop"

function Invoke-Az {
    $json = az @args -o json
    if ($LASTEXITCODE) { throw "az $args failed" }
    $json | ConvertFrom-Json
}

function Get-Setting($Properties, [string] $Path) {
    $value = $Properties
    foreach ($part in $Path.Split(".")) {
        if ($null -eq $value -or -not ($value.PSObject.Properties.Name -contains $part)) { return $null }
        $value = $value.$part
    }
    $value
}

# The settings that decide residency and isolation, by the names Azure gives them on each resource type.
$settings = "publicNetworkAccess", "publicNetworkAccessForIngestion", "allowSharedKeyAccess", "allowBlobPublicAccess",
    "minimumTlsVersion", "disableLocalAuth", "DisableLocalAuth", "features.disableLocalAuth", "enableRbacAuthorization",
    "enablePurgeProtection", "adminUserEnabled", "configuration.ingress.external",
    "vnetConfiguration.infrastructureSubnetId", "vnetConfiguration.internal"
$subscription = "/subscriptions/[0-9a-f-]{36}"

$resources = foreach ($item in Invoke-Az resource list -g $ResourceGroup) {
    $properties = (Invoke-Az resource show --ids $item.id).properties
    $found = [ordered]@{}
    foreach ($name in $settings) {
        $value = Get-Setting $properties $name
        if ($value -is [string]) { $value = $value -replace $subscription, "/subscriptions/..." }
        if ($null -ne $value) { $found[$name] = $value }
    }
    [ordered]@{ name = $item.name; type = $item.type; location = $item.location; settings = $found }
}

$models = foreach ($account in $resources | Where-Object type -eq "Microsoft.CognitiveServices/accounts") {
    Invoke-Az cognitiveservices account deployment list -g $ResourceGroup -n $account.name `
        --query "[].{account: '$($account.name)', name: name, sku: sku.name, capacity: sku.capacity, model: properties.model.name, version: properties.model.version, versionUpgrade: properties.versionUpgradeOption}"
}

$immutability = foreach ($account in $resources | Where-Object type -eq "Microsoft.Storage/storageAccounts") {
    foreach ($container in Invoke-Az storage container-rm list --storage-account $account.name -g $ResourceGroup `
            --query "[?hasImmutabilityPolicy].name") {
        $policy = Invoke-Az storage container immutability-policy show --account-name $account.name -g $ResourceGroup `
            -c $container
        [ordered]@{ account = $account.name; container = $container; state = $policy.state
            days = $policy.immutabilityPeriodSinceCreationInDays; protectedAppendWrites = $policy.allowProtectedAppendWrites
            protectedAppendWritesAll = $policy.allowProtectedAppendWritesAll }
    }
}

$compliance = foreach ($assignment in Invoke-Az policy assignment list -g $ResourceGroup) {
    $states = Invoke-Az policy state list -g $ResourceGroup --filter "policyAssignmentName eq '$($assignment.name)'" `
        --query "[].{resource: resourceId, state: complianceState}"
    [ordered]@{
        assignment = $assignment.displayName
        enforcement = $assignment.enforcementMode
        parameters = $assignment.parameters
        evaluated = @($states).Count
        nonCompliant = @($states | Where-Object state -ne "Compliant" | ForEach-Object { $_.resource -replace $subscription, "/subscriptions/..." })
    }
}

$inventory = [ordered]@{
    generated = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    resourceGroup = $ResourceGroup
    resources = @($resources)
    modelDeployments = @($models)
    immutabilityPolicies = @($immutability)
    policyCompliance = @($compliance)
}
$json = $inventory | ConvertTo-Json -Depth 8
if ($Out) {
    [IO.File]::WriteAllText($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Out), $json + "`n")
    Write-Host "Wrote $Out"
} else {
    $json
}
