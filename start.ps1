$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (!$env:PRISM_DATA_DIR) { $env:PRISM_DATA_DIR = "C:\trading\prism-data" }
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:PRISM_DATA_DIR "venv"
$env:PYTHONPATH = "src"
uv sync --frozen --python 3.12
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if ($args.Count -eq 0) {
    uv run --frozen python -m prism.app --help
} else {
    uv run --frozen python -m prism.app @args
}
exit $LASTEXITCODE
