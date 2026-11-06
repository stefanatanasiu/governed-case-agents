# After `azd deploy`: point the console's ingress at its port. On the first `azd up` the Container App is created with a
# placeholder image, which listens on port 80, so the template sets its ingress to port 80; `azd deploy` then changes
# only the image, and the console, which listens on 8000, would never become ready. A later `azd provision` sets 8000
# by itself, and then this hook changes nothing.
$ErrorActionPreference = 'Stop'
$rg, $app = $env:AZURE_RESOURCE_GROUP, $env:CONSOLE_APP_NAME
if (-not ($rg -and $app)) { throw 'AZURE_RESOURCE_GROUP and CONSOLE_APP_NAME must be set (azd outputs).' }
$port = az containerapp show -g $rg -n $app --query properties.configuration.ingress.targetPort -o tsv
if ($port -ne '8000') {
    az containerapp ingress update -g $rg -n $app --target-port 8000 --output none
    Write-Host "The console's ingress now targets port 8000 (it targeted $port, the placeholder image's port)."
}
