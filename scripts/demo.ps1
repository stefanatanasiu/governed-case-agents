<#
.SYNOPSIS
    Starts the oversight console on this machine, with the live Azure model.

.DESCRIPTION
    Runs the slices built so far (filing completeness, the claimant's corrections or the time limit, allocation by a
    verifiable draw, and the judge and court president gates, with the audit trail and party view) in a browser at
    http://127.0.0.1:<port>/. The agents call the Azure model set in live.local.ps1 and sign in with your Azure CLI
    account (Microsoft Entra ID; no keys); allocation draws take their randomness from the public drand beacon.
    Nothing is deployed to Azure.

    The script creates .venv and installs the console and model-client packages if they are missing. It then checks
    that the Azure CLI can get a token for the model, picks a free port and opens the browser. Cases, audit trails and
    checkpoints stay in .gca\console between runs, so a restart carries on where you left off.

.PARAMETER Deployment
    Override the lead deployment from the settings file. Use -Critic to switch both roles together.

.PARAMETER Critic
    Override the tool-free drafting reviewer on the same Azure AI Services resource.

.PARAMETER Port
    The first port to try. If it is taken, the next free one is used. The default is 8000.

.PARAMETER Reset
    Start with an empty queue. The previous session folder is renamed, not deleted.

.PARAMETER Offline
    Use the scripted model instead of Azure, and a local witness instead of the drand beacon: no sign-in or network
    needed. The fallback if Azure is unavailable.

.PARAMETER NoBrowser
    Don't open a browser.

.PARAMETER Settings
    The settings file to load. The default is live.local.ps1 in the repository root.

.EXAMPLE
    .\scripts\demo.ps1

.EXAMPLE
    .\scripts\demo.ps1 -Deployment mistral-large-4-latest -Critic gpt-6.3-astra

.EXAMPLE
    .\scripts\demo.ps1 -Deployment gpt-6.1-sol -Critic Mistral-Large-3

.EXAMPLE
    .\scripts\demo.ps1 -Offline
#>
[CmdletBinding()]
param(
    [string]$Deployment,
    [int]$Port = 8000,
    [switch]$Reset,
    [switch]$Offline,
    [switch]$NoBrowser,
    [string]$Settings,
    [string]$Critic
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $Settings) { $Settings = Join-Path $repo 'live.local.ps1' }
$python = Join-Path $repo '.venv\Scripts\python.exe'
$state = Join-Path $repo '.gca\console'
$modelVariables = 'GCA_AZURE_OPENAI_BASE_URL', 'GCA_AZURE_OPENAI_ENDPOINT', 'GCA_AZURE_OPENAI_API_VERSION',
    'GCA_AZURE_OPENAI_MODEL', 'GCA_AZURE_SUBSCRIPTION', 'GCA_AZURE_TENANT_ID', 'GCA_FOUNDRY_PROJECT_ENDPOINT',
    'GCA_FOUNDRY_MODEL', 'GCA_ENTROPY_SOURCE', 'GCA_CRITIC_MODEL', 'GCA_DECISION_MODEL', 'GCA_AUTONOMY_PROFILE'
$saved = @{}
foreach ($name in $modelVariables) { $saved[$name] = [Environment]::GetEnvironmentVariable($name) }

function Write-Step([string]$Text) { Write-Host "-> $Text" -ForegroundColor Cyan }

# True if a native command exits with 0. Windows PowerShell 5.1 would otherwise turn its stderr output into an error.
function Test-NativeCommand([scriptblock]$Command) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Command 2>&1 | Out-Null; return $LASTEXITCODE -eq 0 } finally { $ErrorActionPreference = $previous }
}

function Test-PortFree([int]$Number) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Number)
    try { $listener.Start(); return $true } catch { return $false } finally { $listener.Stop() }
}

$exitCode = 0
Push-Location $repo
try {
    # A console already running on this port shares the same session folder: reuse it rather than start a second.
    try { $running = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 } catch { $running = $null }
    if ($running -and $running.model) {
        Write-Host "The console is already running at http://127.0.0.1:$Port/ ($($running.model.label))." -ForegroundColor Yellow
        Write-Host 'Stop it with Ctrl+C in its window to restart it with other options.'
        if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$Port/" }
        return
    }

    if (-not (Test-Path $python)) {
        Write-Step 'Creating .venv'
        if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 -m venv .venv } else { & python -m venv .venv }
        if (-not (Test-Path $python)) { throw 'Could not create .venv. Install Python 3.11 or later.' }
    }
    if (-not (Test-NativeCommand { & $python -c 'import fastapi, uvicorn, jinja2, multipart, azure.identity, agent_framework.openai, opentelemetry.sdk, ortools, governed_case_agents.ui.app' })) {
        Write-Step 'Installing the console, the model clients, tracing and the solver (first run only)'
        & $python -m pip install --disable-pip-version-check --quiet -e '.[ui,openai,foundry,telemetry]'
        if ($LASTEXITCODE -ne 0) { throw 'pip install failed. See the messages above.' }
    }

    # Earned autonomy at a scale a panel can watch: a promotion is proposed after 3 agreed proposals, not 200.
    if (-not $env:GCA_AUTONOMY_PROFILE) { $env:GCA_AUTONOMY_PROFILE = 'demonstration' }

    if ($Offline) {
        $provider = 'scripted'
        $env:GCA_ENTROPY_SOURCE = 'witness'
        Write-Step 'Offline: the scripted model stands in for Azure, and a local witness for the drand beacon'
    }
    else {
        if (Test-Path $Settings) { . $Settings 6>$null }
        # Allocation draws use the public drand beacon; if it cannot be reached, the ledger records that and the
        # local witness supplies the randomness instead.
        if (-not $env:GCA_ENTROPY_SOURCE) { $env:GCA_ENTROPY_SOURCE = 'drand' }
        if ($Deployment) { $env:GCA_AZURE_OPENAI_MODEL = $Deployment }
        if ($Critic) { $env:GCA_CRITIC_MODEL = $Critic }
        if ($env:GCA_AZURE_OPENAI_MODEL -and ($env:GCA_AZURE_OPENAI_BASE_URL -or $env:GCA_AZURE_OPENAI_ENDPOINT)) {
            $provider = 'azure_openai'
            $resource = 'https://cognitiveservices.azure.com'
            $target = "$env:GCA_AZURE_OPENAI_MODEL at $env:GCA_AZURE_OPENAI_BASE_URL$env:GCA_AZURE_OPENAI_ENDPOINT"
            if ($env:GCA_CRITIC_MODEL) { $target += " (draft critic: $env:GCA_CRITIC_MODEL)" }
        }
        elseif ($env:GCA_FOUNDRY_MODEL -and $env:GCA_FOUNDRY_PROJECT_ENDPOINT) {
            $provider = 'foundry'
            $resource = 'https://ai.azure.com'
            $target = "$env:GCA_FOUNDRY_MODEL at $env:GCA_FOUNDRY_PROJECT_ENDPOINT"
        }
        else {
            throw "No model settings found. Set GCA_AZURE_OPENAI_BASE_URL and GCA_AZURE_OPENAI_MODEL in $Settings (see the README, 'Use a live model'), or run with -Offline."
        }
        if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
            throw 'The Azure CLI (az) signs the console in to the model. Install it, or run with -Offline.'
        }
        Write-Step "Checking that your Azure CLI sign-in can reach $target"
        $tokenArguments = @('account', 'get-access-token', '--resource', $resource, '--query', 'expiresOn', '--output', 'tsv')
        if ($env:GCA_AZURE_SUBSCRIPTION) { $tokenArguments += @('--subscription', $env:GCA_AZURE_SUBSCRIPTION) }
        elseif ($env:GCA_AZURE_TENANT_ID) { $tokenArguments += @('--tenant', $env:GCA_AZURE_TENANT_ID) }
        if (-not (Test-NativeCommand { & az @tokenArguments })) {
            $account = if ($env:GCA_AZURE_SUBSCRIPTION) { " with the account that owns subscription $env:GCA_AZURE_SUBSCRIPTION" } else { '' }
            throw "The Azure CLI could not get a token for the model. Run 'az login'$account, then run this script again. Or run with -Offline."
        }
    }

    if ($Reset -and (Test-Path $state)) {
        $archive = "$state-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
        Move-Item -LiteralPath $state -Destination $archive
        Write-Step "Starting empty. The previous session is in $archive"
    }

    $chosen = $null
    foreach ($candidate in $Port..($Port + 20)) {
        if (Test-PortFree $candidate) { $chosen = $candidate; break }
    }
    if (-not $chosen) { throw "Ports $Port to $($Port + 20) are all in use. Choose another with -Port." }

    $arguments = @('-m', 'governed_case_agents.cli', '--state', $state, 'serve', '--model', $provider, '--port', $chosen)
    if (-not $NoBrowser) { $arguments += '--open' }
    & $python @arguments
    $exitCode = $LASTEXITCODE
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $exitCode = 1
}
finally {
    foreach ($name in $modelVariables) {
        if ($null -eq $saved[$name]) { Remove-Item -Path "Env:$name" -ErrorAction SilentlyContinue }
        else { Set-Item -Path "Env:$name" -Value $saved[$name] }
    }
    Pop-Location
}
exit $exitCode
