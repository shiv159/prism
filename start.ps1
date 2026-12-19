$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (!$env:PRISM_DATA_DIR) { $env:PRISM_DATA_DIR = "C:\trading\prism-data" }
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:PRISM_DATA_DIR "venv"
uv sync --frozen --python 3.12
if ($LASTEXITCODE) { exit $LASTEXITCODE }
uv run --frozen python -m src.prism.app
exit $LASTEXITCODE
