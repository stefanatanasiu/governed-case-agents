<#
.SYNOPSIS
    Opens the oversight console deployed to Azure by `azd up`, or starts an empty session there.

.DESCRIPTION
    The Azure counterpart of demo.ps1. Nothing runs on this machine: the console, the supervisor and the agents run
    in the Container App, behind Microsoft Entra sign-in, on the deployment's EU Data Zone models. Case state is in
    Cosmos DB, and the audit trails are in append-only Blob Storage (infra/README.md).

    The script reads the console's address from the azd environment, checks that the console answers and that its
    model is ready, and opens it in the browser. Sign in there with an account assigned to the app.

    A session is a namespace in the deployment's storage: a prefix on every name. -Reset starts a new, empty
    session. The earlier sessions stay in storage untouched, audit trails included, and -Session switches back to
    one of them, such as "default", the one azd up started with. Switching restarts the console with the new
    setting, which takes a minute or two. The session is also kept in the azd environment (GCA_STATE_PREFIX), so a
    later azd up or azd provision keeps it.

    Needs the Azure Developer CLI (azd) for the environment's values, and the Azure CLI (az), signed in, to switch
    sessions.

.PARAMETER Environment
    The azd environment. The default is azd's default environment.

.PARAMETER Reset
    Start a new, empty session, named after the current time.

.PARAMETER Session
    Switch to this session: "default", or a name that -Reset printed, such as session-20261107-2030.

.PARAMETER NoBrowser
    Don't open a browser.

.EXAMPLE
    .\scripts\demo-azure.ps1

.EXAMPLE
    .\scripts\demo-azure.ps1 -Reset

.EXAMPLE
    .\scripts\demo-azure.ps1 -Session default
#>
[CmdletBinding()]
param(
    [string]$Environment,
    [switch]$Reset,
    [string]$Session,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$prefixVariable = 'GCA_STATE_BLOB_PREFIX'

function Write-Step([string]$Text) { Write-Host "-> $Text" -ForegroundColor Cyan }

# Runs a native command and returns its standard output. Its standard error (azd's update notices, az warnings) is
# dropped, and Windows PowerShell 5.1 would otherwise turn it into an error.
function Invoke-Tool([string]$Name, [string[]]$Arguments, [switch]$AllowFailure) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Name @Arguments 2>$null
        $failed = $LASTEXITCODE -ne 0
    }
    finally { $ErrorActionPreference = $previous }
    if ($failed -and -not $AllowFailure) { throw "$Name $($Arguments -join ' ') failed." }
    if ($failed) { return $null }
    return ($output | Out-String).Trim()
}

function Get-SessionName([string]$Prefix) {
    if ($Prefix) { return $Prefix.TrimEnd('/') }
    return 'default'
}

function Get-CurrentPrefix([string]$Group, [string]$App) {
    $query = "properties.template.containers[0].env[?name=='$prefixVariable'].value | [0]"
    return Invoke-Tool az @('containerapp', 'show', '-g', $Group, '-n', $App, '--query', $query, '-o', 'tsv')
}

function Wait-ForRevision([string]$Group, [string]$App) {
    $revision = Invoke-Tool az @('containerapp', 'show', '-g', $Group, '-n', $App, '--query',
        'properties.latestRevisionName', '-o', 'tsv')
    $started = Get-Date
    $restarted = $false
    while ($true) {
        $state = Invoke-Tool az @('containerapp', 'revision', 'show', '-g', $Group, '-n', $App, '--revision', $revision,
            '--query', 'properties.runningState', '-o', 'tsv') -AllowFailure
        if ($state -like 'Running*') { return $revision }
        if ($state -in 'Failed', 'Degraded') { throw "Revision $revision is $state. See infra/README.md, Troubleshooting." }
        $waited = (Get-Date) - $started
        # A new revision has once stayed Activating with no container for many minutes; a restart brought it up.
        if (-not $restarted -and $waited.TotalMinutes -ge 4) {
            Write-Step "Revision $revision is still $state after four minutes: restarting it"
            Invoke-Tool az @('containerapp', 'revision', 'restart', '-g', $Group, '-n', $App, '--revision', $revision) | Out-Null
            $restarted = $true
        }
        if ($waited.TotalMinutes -ge 12) { throw "Revision $revision is still $state. See infra/README.md, Troubleshooting." }
        Start-Sleep -Seconds 10
    }
}

$exitCode = 0
Push-Location $repo
try {
    if ($Reset -and $Session) { throw 'Use -Reset or -Session, not both.' }
    if (-not (Get-Command azd -ErrorAction SilentlyContinue)) {
        throw 'The Azure Developer CLI (azd) holds the deployment''s settings. Install it, and deploy with azd up (infra/README.md).'
    }
    $environmentArguments = @()
    if ($Environment) { $environmentArguments = @('-e', $Environment) }
    $json = Invoke-Tool azd (@('env', 'get-values', '--output', 'json') + $environmentArguments) -AllowFailure
    $values = if ($json) { $json | ConvertFrom-Json } else { $null }
    if (-not ($values -and $values.CONSOLE_URL)) {
        throw 'No deployment found in the azd environment. Deploy with azd up first (infra/README.md), or name the environment with -Environment.'
    }
    $url = $values.CONSOLE_URL.TrimEnd('/') + '/'
    $group, $app = $values.AZURE_RESOURCE_GROUP, $values.CONSOLE_APP_NAME
    $haveAz = [bool](Get-Command az -ErrorAction SilentlyContinue)
    if ($haveAz) { $haveAz = [bool](Invoke-Tool az @('account', 'show', '--query', 'id', '-o', 'tsv') -AllowFailure) }

    if ($Reset -or $Session) {
        if (-not $haveAz) { throw 'Switching sessions needs the Azure CLI (az), signed in: run az login.' }
        if ($Reset) { $name = 'session-' + (Get-Date -Format 'yyyyMMdd-HHmm') } else { $name = $Session.Trim().TrimEnd('/') }
        if ($name -notmatch '^[A-Za-z0-9][A-Za-z0-9-]{0,40}$') {
            throw "A session name has letters, digits and dashes only, such as session-20261107-2030 or default."
        }
        $prefix = if ($name -eq 'default') { '' } else { "$name/" }
        $current = Get-CurrentPrefix $group $app
        if ($current -eq $prefix) {
            Write-Step "The console already uses session '$name'"
        }
        else {
            Write-Step "Switching the console from session '$(Get-SessionName $current)' to '$name'. Nothing is deleted."
            $update = @('containerapp', 'update', '-g', $group, '-n', $app, '--output', 'none')
            if ($prefix) { $update += @('--set-env-vars', "$prefixVariable=$prefix") }
            else { $update += @('--remove-env-vars', $prefixVariable) }
            Invoke-Tool az $update | Out-Null
            # Kept for azd up and azd provision; "default" because Windows PowerShell 5.1 drops an empty argument.
            $kept = if ($prefix) { $prefix } else { 'default' }
            Invoke-Tool azd (@('env', 'set', 'GCA_STATE_PREFIX', $kept) + $environmentArguments) | Out-Null
            Write-Step 'Waiting for the console to restart with the new session (a minute or two)'
            $revision = Wait-ForRevision $group $app
            Write-Step "Revision $revision is running"
        }
    }

    Write-Step "Checking the console at $url"
    $health = $null
    foreach ($attempt in 1..12) {
        try {
            # Decoded as UTF-8 here: Windows PowerShell 5.1 reads JSON sent without a charset as Latin-1.
            $response = Invoke-WebRequest -Uri "${url}healthz" -TimeoutSec 20 -UseBasicParsing
            $health = [Text.Encoding]::UTF8.GetString($response.RawContentStream.ToArray()) | ConvertFrom-Json
            break
        }
        catch { Start-Sleep -Seconds 10 }
    }
    if (-not $health) { throw "The console does not answer at ${url}healthz. See infra/README.md, Troubleshooting." }
    $model = $health.model
    if ($model.state -ne 'ready') {
        Write-Host "The model is $($model.state): $($model.title)" -ForegroundColor Yellow
    }
    $sessionText = if ($haveAz) { Get-SessionName (Get-CurrentPrefix $group $app) } else { 'unknown (az is not signed in)' }

    Write-Host ''
    Write-Host "Oversight console in Azure: $url" -ForegroundColor Green
    Write-Host "  model:   $($model.label)"
    if ($values.GCA_CRITIC_MODEL) { Write-Host "  critic (azd setting): $($values.GCA_CRITIC_MODEL)" }
    Write-Host "  session: $sessionText   (a new, empty one: .\scripts\demo-azure.ps1 -Reset)"
    Write-Host '  Sign in with an account assigned to the app; Acting as chooses the role.'
    Write-Host '  The console runs, and costs money, until azd down.'
    if (-not $NoBrowser) { Start-Process $url }
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $exitCode = 1
}
finally {
    Pop-Location
}
exit $exitCode
