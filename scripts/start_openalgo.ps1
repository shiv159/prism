<#
.SYNOPSIS
Runs static isolation audit first and refuses to start OpenAlgo on any failure.
#>
param(
    [string]$OpenAlgoDir = "C:\trading\prism-openalgo",
    [string]$DataDir = $(if ($env:PRISM_DATA_DIR) { $env:PRISM_DATA_DIR } else { "C:\trading\prism-data" })
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$prismPy = Join-Path $DataDir "venv\Scripts\python.exe"
$env:PYTHONPATH = Join-Path $repoRoot "src"

$checkOut = & $prismPy -c "import json, sys; from prism.live.isolation import audit_openalgo; r = audit_openalgo(sys.argv[1]); print(json.dumps(r.to_dict())); sys.exit(0 if r.isolated else 1)" $OpenAlgoDir
if ($LASTEXITCODE -ne 0) {
    Write-Error "OpenAlgo isolation audit FAILED. Refusing to start. Details: $checkOut"
    exit 1
}

$venvPy = Join-Path $OpenAlgoDir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    throw "OpenAlgo .venv not found at $venvPy"
}

Write-Output "Isolation audit PASSED. Starting OpenAlgo from $OpenAlgoDir on loopback..."
Push-Location $OpenAlgoDir
try {
    & $venvPy app.py
} finally {
    Pop-Location
}
