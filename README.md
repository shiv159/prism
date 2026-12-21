# Prism

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Prism is a local workbench for intraday NIFTY option buying. Write a rule once, backtest separate strategies on verified contracts, compare after costs and hand one selected version to OpenAlgo Analyzer.

**[Start with the Option B Lite implementation guide](docs/superpowers/plans/2026-12-21-option-b-lite.md).** This is the only active design and task list. It includes the flow diagrams, exact rules, migration order, acceptance tests and decisions that still need evidence.

**Gate 1 remains on HOLD.** No verified five-year result or qualified paper session exists. Live execution stays disabled. Positive in-sample results remain inconclusive until holdout and stress validation are available. Prepared exports are offline only.

| Current command | What it does today |
|---|---|
| `./start.ps1` | Syncs the locked environment and prints help. Use the existing interpreter below for offline verification |
| `data prepare` | Read-only DuckDB planning manifest, coverage report, and missing-window estimate (returns exit 1 when diagnostic-only / incomplete) |
| `backtest` | Replays a prepared manifest using dated contract terms. The legacy CSV mode uses a single manual expiry for fixtures |
| `compare` | Prints `comparison.json` from a completed run directory |
| `export` | Exports one selected tested strategy into a fresh immutable release directory offline (no secrets, DB, or network) |
| `shadow` | Retired in Option B Lite (exits 2 pointing to offline `backtest` replay). `live/shadow_runner.py` deleted after caller migration |
| `paper` | Audits sandbox isolation only. Even with its authorization flag it cannot start a session |

## Run the offline checks

Use Python 3.12 and the locked dependencies. From the repository root in PowerShell, prepare the environment if needed.

```powershell
$env:UV_PROJECT_ENVIRONMENT = 'C:\trading\prism-data\venv'
uv sync --frozen --python 3.12
```

The following runs the tests with a fresh short path to avoid Windows Git path limits. Adjust the interpreter and writable temporary parent for your machine.

```powershell
$py = 'C:\trading\prism-data\venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PRISM_DATA_DIR = Join-Path $env:TEMP ('prism-check-' + [guid]::NewGuid())
$env:NUMBA_CACHE_DIR = Join-Path $env:TEMP 'prism-review-numba'
$base = 'C:\workspace\p-' + [guid]::NewGuid().ToString().Substring(0,10)
if (Test-Path -LiteralPath $base) { throw 'Choose a fresh test directory' }
& $py -m pytest tests/option2 tests/probes -q -p no:cacheprovider --basetemp=$base
```

Optional checks in the same shell use mock transports and an offline manifest. No broker credentials are needed.

```powershell
& $py scripts/validate_dhan.py --mock
& $py scripts/validate_dhan.py --dry-run
& $py scripts/qualify_openalgo.py --mock
```

## Inspect historical coverage

For the prepared workflow, use the [offline command contract](docs/superpowers/plans/2026-12-21-option-b-lite.md#target-command-contract). Regenerate old manifests in fresh directories. Preparation checks each expected regular session against the exchange calendar and reads one trading day at a time. Replay checks the calendar, source, configuration, database, registry and terms before reading monthly partitions. A missing session or missing evidence prevents verified scoring.

With an existing Prism market cache, this command reads DuckDB in read-only mode and writes a fresh report under the temporary directory. It does not download data. Without an independent expiry registry, verified reconstruction stays blocked.

```powershell
$py = 'C:\trading\prism-data\venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$env:NUMBA_CACHE_DIR = Join-Path $env:TEMP 'prism-review-numba'
$out = Join-Path $env:TEMP ('prism-march-' + [guid]::NewGuid())
& $py scripts/plan_phase1.py 'C:\trading\prism-data\market.duckdb' $out
if ($LASTEXITCODE -ne 0) { throw 'Planner failed' }
Write-Output $out
```

The [March files](docs/evidence/march-2026/README.md) are an older snapshot. Use the fresh output for local coverage. The [Dhan reference](docs/reference/dhan-api-docs.md#historical-rolling-options-data) describes the vendor format only.

## External operations

Keep credentials outside the repository, OneDrive and the research store. Test with fixtures and mocks. Downloads, credential or environment changes, market connections, hosting and sandbox actions need separate authorization. Do not enable live mode. See the [deployment status](deploy/README.md) before touching any service files.
