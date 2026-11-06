# Before `azd down`: remove the immutability policy on the audit-log container, which this demonstration leaves
# unlocked, so the resource group can be deleted within the policy's retention period. A production deployment locks
# the policy, and then nothing can remove the audit trails or the ledger before the retention period ends.
# Then delete the console's sign-in app registration, which the post-provision hook created outside the resource group.
$ErrorActionPreference = 'Stop'
$rg, $account = $env:AZURE_RESOURCE_GROUP, $env:AZURE_STORAGE_ACCOUNT
$name = "gca-console-$env:AZURE_ENV_NAME"
foreach ($appId in @(az ad app list --display-name $name --query '[].appId' -o tsv)) {
    if ($appId) {
        az ad app delete --id $appId --output none
        Write-Host "Deleted the app registration $name ($appId)."
    }
}
if (-not ($rg -and $account)) {
    Write-Host 'No storage account in this environment: nothing to unlock.'
    exit 0
}
$policy = az storage container immutability-policy show --resource-group $rg --account-name $account `
    --container-name audit-log --output json 2>$null | ConvertFrom-Json
if ($policy -and $policy.etag -and $policy.state -eq 'Unlocked') {
    az storage container immutability-policy delete --resource-group $rg --account-name $account `
        --container-name audit-log --if-match $policy.etag --output none
    Write-Host "Removed the unlocked immutability policy on audit-log in $account."
} elseif ($policy -and $policy.state -eq 'Locked') {
    Write-Host 'The immutability policy is locked: the storage account stays until its retention period ends.'
}
