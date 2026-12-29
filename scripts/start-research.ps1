param([ValidateRange(1024, 65535)][int]$Port = 18765)
$savedVariables = @{}
foreach ($name in @('PRISM_RESEARCH_DIR','PRISM_DATA_DIR','UV_PROJECT_ENVIRONMENT','NUMBA_CACHE_DIR','PYTHONPATH')) {
    $savedVariables[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
Push-Location
try {
    $ErrorActionPreference = 'Stop'
    Set-Location (Split-Path -Parent $PSScriptRoot)
    if (!$env:PRISM_RESEARCH_DIR) { $env:PRISM_RESEARCH_DIR = 'C:/trading/prism-research' }
    $researchPython = uv python find --system --no-project 3.12
    if ($LASTEXITCODE) { throw 'Install Python 3.12 with uv before launching Prism Research.' }
    $researchRoot = & $researchPython -c 'import sys; from pathlib import Path; print(Path(sys.argv[1]).resolve())' $env:PRISM_RESEARCH_DIR
    if ($LASTEXITCODE) { throw 'Could not resolve the research directory.' }
    $legacyRoot = 'C:\trading\prism-data'
    if ($researchRoot -eq $legacyRoot -or $researchRoot.StartsWith("$legacyRoot\", [StringComparison]::OrdinalIgnoreCase) -or $legacyRoot.StartsWith("$researchRoot\", [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Choose a research directory separate from C:\trading\prism-data.'
    }
    $env:PRISM_RESEARCH_DIR = $researchRoot
    $env:PRISM_DATA_DIR = $researchRoot
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $env:PRISM_RESEARCH_DIR 'venv'
    $env:NUMBA_CACHE_DIR = Join-Path $env:PRISM_RESEARCH_DIR 'numba'
    $env:PYTHONPATH = 'src'
    uv sync --frozen --group research --python 3.12
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    Push-Location dashboard
    try {
        if (!(Test-Path -LiteralPath node_modules/echarts/package.json) -or
            !(Test-Path -LiteralPath node_modules/.package-lock.json) -or
            (Get-Item package-lock.json).LastWriteTimeUtc -gt (Get-Item node_modules/.package-lock.json).LastWriteTimeUtc) {
            npm.cmd ci
            if ($LASTEXITCODE) { exit $LASTEXITCODE }
        }
        npm.cmd run build
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
    } finally {
        Pop-Location
    }
    & (Join-Path $env:UV_PROJECT_ENVIRONMENT 'Scripts/python.exe') -m uvicorn api.app:app --host 127.0.0.1 --port $Port
    exit $LASTEXITCODE

} finally {
    foreach ($name in $savedVariables.Keys) {
        [Environment]::SetEnvironmentVariable($name, $savedVariables[$name], 'Process')
    }
    Pop-Location
}
