<#
.SYNOPSIS
Creates the external PRISM secrets directory with user-only ACLs and template files.
Never overwrites existing .env files and never writes credentials inside the repository.
#>
param(
    [string]$SecretsDir = $(if ($env:PRISM_SECRETS_DIR) { $env:PRISM_SECRETS_DIR } else { "C:\trading\prism-secrets" })
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$resolved = [System.IO.Path]::GetFullPath($SecretsDir)

if ($resolved.StartsWith($repoRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to create secrets directory inside repository: $resolved"
}

$dataDir = if ($env:PRISM_DATA_DIR) { [System.IO.Path]::GetFullPath($env:PRISM_DATA_DIR) } else { "C:\trading\prism-data" }
if ($resolved.StartsWith($dataDir, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to create secrets directory inside PRISM_DATA_DIR: $resolved"
}

if (-not (Test-Path $resolved)) {
    New-Item -ItemType Directory -Path $resolved -Force | Out-Null
}

# Restrict directory access to the current Windows user only.
icacls $resolved /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to apply user-only ACL to $resolved"
}

$dhanExample = Join-Path $resolved "dhan.env.example"
if (-not (Test-Path $dhanExample)) {
    @"
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_access_token
"@ | Set-Content -Path $dhanExample -Encoding UTF8
}

$openAlgoExample = Join-Path $resolved "openalgo.env.example"
if (-not (Test-Path $openAlgoExample)) {
    @"
OPENALGO_HOST=http://127.0.0.1:5000
OPENALGO_WS_URL=ws://127.0.0.1:8765
OPENALGO_API_KEY=your_openalgo_api_key
OPENALGO_WEBHOOK_TOKEN=your_optional_webhook_token
"@ | Set-Content -Path $openAlgoExample -Encoding UTF8
}

Write-Output "Secrets directory ready at $resolved (user-only ACL applied; existing .env files untouched)."
