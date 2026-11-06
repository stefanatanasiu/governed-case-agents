# Sign-in for the console in Azure (WP-03, ADR-011): Microsoft Entra ID through Container Apps authentication.
# Creates or updates an app registration whose sign-in requires an assignment, assigns the person deploying, and turns
# authentication on for every path except /healthz, which the platform's probes and the verification use.
# azd runs this after every provision, with the deployment's outputs in the environment.
$ErrorActionPreference = 'Stop'
$rg, $app, $fqdn = $env:AZURE_RESOURCE_GROUP, $env:CONSOLE_APP_NAME, $env:CONSOLE_FQDN
if (-not ($rg -and $app -and $fqdn)) { throw 'AZURE_RESOURCE_GROUP, CONSOLE_APP_NAME and CONSOLE_FQDN must be set (azd outputs).' }

$name = "gca-console-$env:AZURE_ENV_NAME"
$redirect = "https://$fqdn/.auth/login/aad/callback"
$tenant = az account show --query tenantId -o tsv

$appId = az ad app list --display-name $name --query '[0].appId' -o tsv
if (-not $appId) {
    Write-Host "Creating the app registration $name"
    $appId = az ad app create --display-name $name --sign-in-audience AzureADMyOrg --web-redirect-uris $redirect `
        --enable-id-token-issuance true --query appId -o tsv
} else {
    az ad app update --id $appId --web-redirect-uris $redirect --enable-id-token-issuance true --output none
}

# Only people assigned to the app may sign in: the deploying user now; others through Enterprise applications.
$sp = az ad sp list --filter "appId eq '$appId'" --query '[0].id' -o tsv
if (-not $sp) { $sp = az ad sp create --id $appId --query id -o tsv }
az ad sp update --id $sp --set appRoleAssignmentRequired=true --output none
$user = az ad signed-in-user show --query id -o tsv
$assigned = az rest --method GET --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$sp/appRoleAssignedTo" `
    --query "value[?principalId=='$user'] | length(@)" -o tsv
if ($assigned -eq '0') {
    $body = @{ principalId = $user; resourceId = $sp; appRoleId = '00000000-0000-0000-0000-000000000000' } | ConvertTo-Json -Compress
    $file = New-TemporaryFile
    Set-Content -Path $file -Value $body -Encoding utf8
    az rest --method POST --uri "https://graph.microsoft.com/v1.0/servicePrincipals/$sp/appRoleAssignedTo" `
        --headers 'Content-Type=application/json' --body "@$file" --output none
    Remove-Item $file
}

# No client secret: sign-in uses the OpenID Connect ID token, so there is no secret to store or rotate.
az containerapp auth microsoft update -g $rg -n $app --client-id $appId `
    --issuer "https://login.microsoftonline.com/$tenant/v2.0" --yes --output none
az containerapp auth update -g $rg -n $app --enabled true --unauthenticated-client-action RedirectToLoginPage `
    --redirect-provider azureactivedirectory --excluded-paths '/healthz' --output none
Write-Host "Sign-in is on: https://$fqdn/ (Microsoft Entra ID, assigned users only)"
