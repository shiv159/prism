<#
.SYNOPSIS
Creates the external PRISM secrets directory with user-only ACLs and template files.
Never overwrites existing .env files and never writes credentials inside the repository.
#>
param(
    [string]$SecretsDir = $(if ($env:PRISM_SECRETS_DIR) { $env:PRISM_SECRETS_DIR } else { "C:\trading\prism-secrets" })
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path.TrimEnd('\') + '\'
$resolved = [System.IO.Path]::GetFullPath($SecretsDir).TrimEnd('\') + '\'

if ($resolved.StartsWith($repoRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to create secrets directory inside repository: $resolved"
}

$rawDataDir = if ($env:PRISM_DATA_DIR) { [System.IO.Path]::GetFullPath($env:PRISM_DATA_DIR) } else { "C:\trading\prism-data" }
$dataDir = $rawDataDir.TrimEnd('\') + '\'
if ($resolved.StartsWith($dataDir, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to create secrets directory inside PRISM_DATA_DIR: $resolved"
}

$resolvedDir = $resolved.TrimEnd('\')
if (-not (Test-Path $resolvedDir)) {
    New-Item -ItemType Directory -Path $resolvedDir -Force | Out-Null
}

# Restrict directory access to the current Windows user SID only (domain-safe).
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls $resolvedDir /inheritance:r /grant:r "*${sid}:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to apply user-only ACL to $resolvedDir"
}

$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$dhanExample = Join-Path $resolvedDir "dhan.env.example"
if (-not (Test-Path $dhanExample)) {
    $dhanContent = "DHAN_CLIENT_ID=your_client_id`r`nDHAN_ACCESS_TOKEN=your_access_token`r`n"
    [System.IO.File]::WriteAllText($dhanExample, $dhanContent, $utf8NoBom)
}

$openAlgoExample = Join-Path $resolvedDir "openalgo.env.example"
if (-not (Test-Path $openAlgoExample)) {
    $oaContent = "OPENALGO_HOST=http://127.0.0.1:5000`r`nOPENALGO_WS_URL=ws://127.0.0.1:8765`r`nOPENALGO_API_KEY=your_openalgo_api_key`r`nOPENALGO_WEBHOOK_TOKEN=your_optional_webhook_token`r`n"
    [System.IO.File]::WriteAllText($openAlgoExample, $oaContent, $utf8NoBom)
}

Write-Output "Secrets directory ready at $resolvedDir (user-only ACL applied; existing .env files untouched)."
