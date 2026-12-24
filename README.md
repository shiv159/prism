# Prism

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Prism is a local workbench for intraday NIFTY option buying. Write a rule once, backtest separate strategies on verified contracts, compare after costs and hand one selected version to OpenAlgo Analyzer.

**[Start with the research and OpenAlgo export plan](docs/superpowers/plans/2026-12-23-prism-research-and-openalgo-export.md).** The [Option B Lite guide](docs/superpowers/plans/2026-12-21-option-b-lite.md) covers the historical research workflow.

**Gate 1 remains on HOLD.** No verified five-year result or qualified paper session exists. Live execution stays disabled. Positive in-sample results remain inconclusive until holdout and stress validation are available. The default export records decisions in OpenAlgo Analyzer and cannot place orders.

| Current command | What it does today |
|---|---|
| `./start.ps1` | Syncs the locked environment and prints help. Use the existing interpreter below for offline verification |
| `data prepare` | Read-only DuckDB planning manifest, coverage report, and missing-window estimate (returns exit 1 when diagnostic-only / incomplete) |
| `backtest` | Replays a prepared manifest using dated contract terms. The legacy CSV mode uses a single manual expiry for fixtures |
| `compare` | Prints `comparison.json` from a completed run directory |
| `export` | Exports one selected tested strategy into a fresh immutable release directory offline (no secrets, DB, or network) |

## Run a strategy in OpenAlgo Analyzer

~~~powershell
./start.ps1 backtest --prepared prepared/manifest.json --out run
./start.ps1 compare --run run
./start.ps1 export --run run --strategy ema_nifty_1m --out release
~~~

Upload the generated Python file in **OpenAlgo Python Strategies** and set its schedule. OpenAlgo provides the API key and host, starts and stops the script, and keeps its log. Prism can be closed. The [hosting guide](docs/openalgo-hosting.md) explains the candle timing and log fields.

## Compare data and replay archived recordings offline

Use these optional commands with existing snapshots and fresh output directories.

~~~powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONPATH = 'src'
& $py -m prism.app parity bars --left dhan.json --right openalgo.json --out bar-diff
& $py -m prism.app parity replay --run run --strategy orb_nifty_1m --events recorded.jsonl --out replay
& $py -m prism.app export --run run --strategy orb_nifty_1m --purpose offline --out offline-release
& $py -I offline-release/orb_nifty_1m_v1_0.py --events recorded.jsonl
& $py -m prism.app parity execution --events recorded.jsonl --rms snapshot.json --run run --out execution-check
~~~

Use CSV or Parquet with `ts,open,high,low,close`, or a local DuckDB file with a manifest `table` name. Declare `volume_basis`, `volume_unit`, `oi_unit` and `tick_size` only where known. Options need `underlying,expiry,strike,opt_type`. Rolling rows need expiry flag/code plus manifest paths `expiry_registry` and `contract_terms`. The comparison writes `summary.json` and `differences.csv`. Missing rows and price drift still need review.

Replay consumes ordered, checksummed JSONL from [EvidenceWriter](src/prism/hosted/evidence.py). See the [fixture](tests/option2/test_parity_replay.py) for bar and decision records. Add `--against other.jsonl` to measure input and signal changes on a second tape separately. An incomplete or no-positive-signal comparison cannot pass. Native OpenAlgo stdout logs are separate from these legacy tapes.

See the [parity runbook](docs/parity-runbook.md), [RMS binding](docs/rms-binding.md) and [cutover audit](docs/cutover.md) for archived session evidence. Inspect `execution-check/qualification.json` and `execution-check/report.md` for contract, order, fill, exposure, timing, cost and P&L comparisons. These reports do not grant deployment approval.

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
