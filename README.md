# PRISM

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Offline research prototype for Spot-driven derivative strategies. **Gate 1 is on HOLD.** No Dhan credentials, order submission, cloud deployment or real market data are used.

## Run locally

Install uv and use Python 3.12. From this repository in PowerShell run

```powershell
$env:PRISM_DATA_DIR = 'C:\trading\prism-data'
$env:UV_PROJECT_ENVIRONMENT = "$env:PRISM_DATA_DIR\venv"
uv sync --frozen --python 3.12
uv run --frozen pytest -q
uv run --frozen python scripts/probe_contracts.py --offline
uv run --frozen python -m src.prism.demo
```

On Linux use an external virtual environment and set PRISM_DATA_DIR to a private folder. The default output directory is ~/.prism-data on Linux. Keep secrets out of the repository. The old C:\trading\prism directory is a backup. Edit this checkout only.

## Inspect the demo

Open mock/report.html under PRISM_DATA_DIR. Repeated runs replace the generated mock files. The demo uses one synthetic IST session, two NIFTY opening-range strategies and a fixed expiry. It stores Spot and option fixtures in DuckDB, executes simulated decisions at the next open, applies slippage and SDK contract-note fees, and writes trades and equity to Parquet. Fees settle at session end. Equity is marked at minute opens. A ZIP restore drill verifies all six files and opens the restored database.

The shadow JSON records hypothetical RMS actions against matching fixture contracts. This mapping has no order transport. A passing CI run establishes offline behavior only. The synthetic returns have no predictive value.

## Remaining validation

- M1 requires provider observations, independent exchange evidence and isolated server qualification. See [Gate 1](docs/evidence/gate-1.md).
- M2–M4 are provisional. Full filters, real futures and margin behavior, historical reconstruction, risk controls, performance benchmarks and strategy promotion remain open. Missing quotes stop the demo.
- M5–M6 cover offline mapping, fault fixtures, local restore and CI only. Server recovery, sandbox sessions, OCI services, backups and rollout remain unverified. No workflow deploys or trades.

See the [implementation plan](docs/plans/2026-12-19-1611-feat-prism-contract-validation-plan.md).

