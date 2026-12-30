# Prism

**[Drop-in Python strategies](docs/python-plugins.md)** — Save a reviewed Python file in `strategies/`, run `./start.ps1 strategies list`, then validate, backtest and export it from the CLI or [Research dashboard](docs/research-dashboard.md). Start with [EMA crossover](strategies/ema_cross.py) or [state and SDK reads](strategies/momentum.py).

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Prism is a local workbench for intraday NIFTY option buying. Write a rule once, backtest separate strategies on verified contracts, compare after costs and hand one selected version to OpenAlgo Analyzer.

**Research is not a profitability claim.** Historical comparisons do not guarantee future results. Research exports default to recording decisions in Analyze mode. [Enable sandbox entries for one session](docs/rms-binding.md). OpenAlgo RMS owns sandbox orders and exits. Live execution stays disabled.

| Current command | What it does today |
|---|---|
| `./start.ps1` | Syncs the locked environment and prints help. Use the existing interpreter below for offline verification |
| `data prepare` | Verified session and contract evidence from read-only DuckDB data (returns exit 1 when diagnostic-only / incomplete) |
| `backtest` | Replays one Python strategy using a prepared manifest and dated contract terms |
| `compare` | Prints `comparison.json` from a completed run directory |
| `export` | Builds one standalone Python strategy for OpenAlgo Analyzer or offline replay |

## Run a strategy in OpenAlgo Analyzer

See [RMS binding](docs/rms-binding.md) for offline export, manual upload and
hosted sandbox validation. Run `python -m pytest tests/test_analyzer_scenarios.py`
for offline CE and PE scenarios across the shipped examples.

~~~powershell
./start.ps1 backtest --strategy ema_tunable --prepared prepared/manifest.json --out run
./start.ps1 compare --run run
./start.ps1 export --run run --strategy ema_tunable --out release
~~~

Upload the generated Python file in **OpenAlgo Python Strategies** and set its schedule. Keep OpenAlgo in Analyze mode; the export fails closed if Analyze mode, contract verification, quotes or reconciliation are unavailable. OpenAlgo starts and stops the script and keeps its log. Prism can be closed. The [hosting guide](docs/openalgo-hosting.md) explains the safety checks and candle timing.

## Compare data and replay a Python release offline

Use these optional commands with existing snapshots and fresh output directories.

~~~powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONPATH = 'src'
& $py -m prism.app parity bars --left dhan.json --right openalgo.json --out bar-diff
& $py -m prism.app export --run run --strategy ema_tunable --purpose offline --out offline-release
& $py -I offline-release/ema_tunable_v1.0.py --replay run/tape.json
~~~

Use CSV or Parquet with `ts,open,high,low,close`, or a local DuckDB file with a manifest `table` name. Declare `volume_basis`, `volume_unit`, `oi_unit` and `tick_size` only where known. Options need `underlying,expiry,strike,opt_type`. Rolling rows need expiry flag/code plus manifest paths `expiry_registry` and `contract_terms`. The comparison writes `summary.json` and `differences.csv`. Missing rows and price drift still need review.

Each Python export replays the saved tape and checks the decisions before publication. Use the same strategy version, execution settings and source files as the backtest.

## Run the offline checks

Use Python 3.12 and the locked dependencies. From the repository root in PowerShell, prepare the environment if needed.

```powershell
$env:UV_PROJECT_ENVIRONMENT = 'C:\trading\prism-data\venv'
uv sync --frozen --group research --python 3.12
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
& $py -m pytest tests -q -p no:cacheprovider --basetemp=$base
```

Optional checks in the same shell use mock transports and an offline manifest. No broker credentials are needed.

```powershell
& $py scripts/validate_dhan.py --mock
& $py scripts/validate_dhan.py --dry-run
```

## Inspect historical coverage

Follow the [Python strategy example](docs/python-plugins.md#run-a-local-example) to prepare a fresh manifest. Preparation checks expected sessions and dated contracts. Replay checks the option candles required by the selected strategy. The execution settings in [config/execution.yaml](config/execution.yaml) cover the account, costs, cutoffs and sandbox routes. Strategy definitions belong in Python files only.

For older runs, keep their original snapshots and receipts. Existing reports remain available for inspection. Rerun research with a Python strategy before making a new export. Use `ema_tunable` for adjustable EMA periods and `orb_nifty_1m` for the opening range. The Python versions use premium exits and do not implement the old spot reward multiple or dual-exit comparison.

The [March files](docs/evidence/march-2026/README.md) are an older snapshot. Use the fresh output for local coverage. The [Dhan reference](docs/reference/dhan-api-docs.md#historical-rolling-options-data) describes the vendor format only.

## External operations

Keep credentials outside the repository, OneDrive and the research store. Test with fixtures and mocks. Downloads, credential or environment changes, market connections, hosting and sandbox actions need separate authorization. Do not enable live mode. See the [deployment status](deploy/README.md) before touching any service files.
