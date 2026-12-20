# PRISM (Option 2)

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Lean Spot-signal backtester and OpenAlgo Strategy RMS (`batch` mode) runner for Indian index options. **Gate 1 is on HOLD.** Live trading is disabled.

> **Qualification boundary:** Current live sandbox evidence covers a single-strategy **Option 2A `batch` lifecycle smoke test** (`orb_batch_test`, `id=1`: start, run-scoped order/event check, duplicate suppression, kind guard, `close_all`). Multi-strategy portfolio replay, continuous tick-to-bar execution, live WebSocket streaming (`:8765`), server-side daily loss-cap enforcement, and SL cancellation timing remain unverified.

The previous mock web prototype is preserved in Git at tag `archive/mock-ui-v0`.

## Architecture

1. **`src/prism/lock.py` & `src/prism/credentials.py`** — Non-unlinking OS advisory lock (`msvcrt.locking` / `fcntl.flock`) and redacted external credentials loader rejecting repo, OneDrive, and `PRISM_DATA_DIR` paths.
2. **`src/prism/data/`** — Read-only Dhan v2 historical probe (`dhan_manifest.py`, `downloader.py`: hard-capped 10-request ledger, zero retries, UTC epoch timestamps in `market.duckdb`) and causal Black-76 option reconstructor (`rebuild_options.py`: no `CARRY_1_2M` lookahead).
3. **`src/prism/core/` & `src/prism/backtest/`** — Pure Spot rules (`strike.py` with fixed `+` OTM formula, `orb.py` enforcing `exit_at <= 15:05` and `square_off_cutoff <= 15:10`), public-API wrappers (`reference.py`, `indicators.py`), and causal backtest runner (`runner.py`). Zero private `openalgo.*._*` imports.
4. **`src/prism/live/`** — Static OpenAlgo isolation auditor (`isolation.py`), sole `openalgo.api` / Strategy RMS gateway (`oa.py`: read-only `analyzerstatus()` check, never toggles mode, redacts webhook tokens), thin Spot-signal dispatcher (`signal_runner.py`), and 12-check (`A1–A5`) sandbox qualification suite (`qualify.py`).

## Offline Verification

```powershell
$env:PRISM_DATA_DIR = 'C:\trading\prism-data'
$env:UV_PROJECT_ENVIRONMENT = "$env:PRISM_DATA_DIR\venv"
uv sync --frozen --python 3.12
uv run --frozen pytest tests/option2 tests/probes -q
uv run --frozen python scripts/validate_dhan.py --mock
uv run --frozen python scripts/validate_dhan.py --dry-run
uv run --frozen python scripts/qualify_openalgo.py --mock
```

## Local Qualification (Non-Live)

1. **Secrets folder (outside repo/OneDrive):**
   ```powershell
   .\scripts\setup_secrets.ps1
   ```
2. **Isolated OpenAlgo Server (`VALID_BROKERS='dhan_sandbox'`, loopback-only):**
   ```powershell
   .\scripts\setup_openalgo.ps1
   .\scripts\start_openalgo.ps1
   ```
   Open `http://127.0.0.1:5000`, enable **Analyzer / Sandbox Mode**, generate your API key at `/apikey`, and store it in `C:\trading\prism-secrets\openalgo.env`.
   ```powershell
   uv run --frozen python scripts/qualify_openalgo.py --check-config
   uv run --frozen python scripts/qualify_openalgo.py --read-only
   uv run --frozen python scripts/qualify_openalgo.py --run-authorized --authorize-sandbox-orders
   ```
3. **Read-only Dhan Historical Probe (up to 10 requests):**
   Store `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN` in `C:\trading\prism-secrets\dhan.env`.
   ```powershell
   uv run --frozen python scripts/validate_dhan.py --check-config
   uv run --frozen python scripts/validate_dhan.py --run-authorized --confirm-read-only-budget 10
   ```
