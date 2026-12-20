<#
.SYNOPSIS
Prepares C:\trading\prism-openalgo\.env for isolated dhan_sandbox qualification ONLY if missing.
Never modifies OpenAlgo source files and never overwrites an existing .env.
#>
param(
    [string]$OpenAlgoDir = "C:\trading\prism-openalgo",
    [string]$DataDir = $(if ($env:PRISM_DATA_DIR) { $env:PRISM_DATA_DIR } else { "C:\trading\prism-data" })
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $OpenAlgoDir)) {
    throw "OpenAlgo directory not found: $OpenAlgoDir"
}

$venvPy = Join-Path $OpenAlgoDir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    throw "OpenAlgo .venv not found at $venvPy"
}

$envPath = Join-Path $OpenAlgoDir ".env"
if (-not (Test-Path $envPath)) {
    # Generate fresh local cryptographic secrets without printing them.
    $secretGen = & $venvPy -c "import secrets; print(secrets.token_hex(32)); print(secrets.token_hex(32)); print(secrets.token_hex(16))"
    $lines = $secretGen -split "`r?`n" | Where-Object { $_ }
    $appKey = $lines[0]
    $pepper = $lines[1]
    $fernetSalt = $lines[2]

$envContent = @"
APP_KEY='$appKey'
API_KEY_PEPPER='$pepper'
FERNET_SALT='$fernetSalt'
FLASK_HOST_IP='127.0.0.1'
FLASK_PORT='5000'
HOST_SERVER='http://127.0.0.1:5000'
WEBSOCKET_HOST='127.0.0.1'
WEBSOCKET_PORT='8765'
WEBSOCKET_URL='ws://127.0.0.1:8765'
ZMQ_HOST='127.0.0.1'
ZMQ_PORT='5555'
FLASK_DEBUG='False'
NGROK_ALLOW='FALSE'
BROKER_CONNECTION_KEEPALIVE='FALSE'
VALID_BROKERS='dhan_sandbox'
DATABASE_URL='sqlite:///db/openalgo.db'
SANDBOX_DATABASE_URL='sqlite:///db/sandbox.db'
"@
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($envPath, $envContent + "`r`n", $utf8NoBom)
    Write-Output "Created isolated .env at $envPath (VALID_BROKERS='dhan_sandbox', loopback-only)."
} else {
    Write-Output "Existing .env preserved at $envPath."
}

$qualDir = Join-Path $DataDir "openalgo-qualification"
New-Item -ItemType Directory -Force -Path $qualDir | Out-Null

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$prismPy = Join-Path $DataDir "venv\Scripts\python.exe"
$env:PYTHONPATH = Join-Path $repoRoot "src"
$auditJson = & $prismPy -c "import json, sys; from prism.live.isolation import audit_openalgo; print(json.dumps(audit_openalgo(sys.argv[1]).to_dict(), indent=2))" $OpenAlgoDir
$auditPath = Join-Path $qualDir "openalgo-setup.json"
Set-Content -Path $auditPath -Value $auditJson -Encoding UTF8
Write-Output "Saved redacted isolation audit to $auditPath."
