# Prism and OpenAlgo implementation plan

**23 December 2026 · Phase 1 · Gate 1 HOLD · Live execution disabled**

> **For agentic workers** — Use `superpowers:executing-plans` or `superpowers:subagent-driven-development` to implement one task at a time. Check each box only after verification.

**Goal** — Backtest NIFTY option-buying strategies on verified data, compare results after costs and qualify one strategy in OpenAlgo sandbox using the same signal code.

**Architecture** — Prism owns historical data, signals, simulation, entry limits and reconciliation. OpenAlgo Strategy RMS owns contract resolution at entry, orders, fills, premium exits and scheduled square-off. Keep OpenAlgo unmodified and record the tested server revision.

**Stack** — Python 3.12, OpenAlgo SDK 2.4.1, DhanHQ, DuckDB, pandas, YAML, HTTPX, SQLite, pytest and uv. Reuse existing dependencies and Prism’s file lock.

**Spec** — This revision consolidates the December 23 decisions and supersedes the conflicting execution and exit choices in [Option B Lite](2026-12-21-option-b-lite.md) when adopted. The [README](../../../README.md) describes today's commands. The commands below are implementation targets.

## Global constraints

- One host, one runner, one strategy pair, one open or pending position. Start with `orb_nifty_1m`. Keep EMA and previous-day rules available for independent research.
- NIFTY MIS, one BUY leg, one dated lot, nearest listed expiry including monthly replacement weeks. Fixed offset from ATM between −2 and +2. Use the same CE/PE offset convention across systems.
- Spot generates entries. Premium stop 20%, target 40%, overall loss trigger ₹2,400 per run, square-off at 15:05 IST. First exit wins. Disable trailing, automatic re-entry and scheduled entry. No spot exits in the Phase 1 model.
- At most two starts across CE and PE per IST session. No entries at or after 15:00. ₹5,000 is a daily risk budget. Fills can exceed thresholds. Keep money in paise or decimal units.
- Unknown state blocks entries. Recovery, monitoring and exit reconciliation continue while entries are halted. Never place a second broker order to compensate for an uncertain RMS response.
- No changes to broker settings, data downloads, sandbox sessions or live orders as part of offline development. Use mocks and saved, sanitized fixtures. Store runtime files outside Git under `PRISM_DATA_DIR`.

## Review focus

| Failure to reproduce | Required outcome | Task |
|---|---|---|
| History and buffered ticks contain the same closing minute | One decision at most, no stale replay | 4 |
| An option leaves the downloaded band while held | Visible coverage failure, no substitute contract | 2 |
| The process dies immediately after sending a start | Recover the intent and block new starts until resolved | 5 |
| A different run takes over the same RMS strategy | Never knowingly stop the replacement run | 6 |
| Buy and sell totals match across different strikes | Reconciliation fails | 7 |

## What changes

Paths below are relative to the repository root. Short source paths start at `src/prism/` and test names at `tests/option2/`.

| Area | Files and responsibilities |
|---|---|
| Rules | Update `core/registry.py` and `config/strategies.yaml`. Reuse `core/context.py`, `core/decisions.py`, `core/reference.py` and existing signals. |
| Market data | Extend `data/downloader.py`, create `data/expiry_map.py` and reuse `data/rebuild_options.py`. |
| Research | Update `backtest/portfolio.py`, `backtest/runner.py` and `backtest/reporting.py`. Keep one replay engine. |
| Session | Fix `live/bar_builder.py`. Create `live/state.py` for persistence, `live/rms_client.py` for RMS requests and `live/runner.py` for orchestration. |
| Delivery | Update `app.py`, `README.md`, `.github/workflows/checks.yml` and tests. Retire obsolete paths last. |

## Implementation sequence

For each task, add the named tests first and run the indicated pytest selection with `uv run --frozen pytest tests/option2 -q -k "SELECTION"`. Confirm a failure for the intended reason. Implement the change, rerun the same selection and commit only the task files once green. Use a clean baseline and record the original revision for rollback.

### 1. Define the shared strategy settings

- [ ] Run the offline checks below and record existing failures before making changes.
- [ ] Add `test_phase1_limits` and `test_phase1_config` to `test_shared_core.py`. Reject three starts, offsets outside ±2, missing risk values, invalid percentages, multiple lots and live mode. Selection `phase1`.
- [ ] Extend `StrategyDefinition`, YAML validation and configuration fingerprints with `option_sl_pct=0.20`, `option_target_pct=0.40`, `overall_sl_mtm=2400`, `max_trades_per_day=2`, `max_daily_loss=5000`, `fee_reserve=100` and `slippage_reserve`. Use ₹0 extra reserve only as an explicit baseline scenario. Record the reserve used. Convert fractions to RMS percentages once at the boundary.
- [ ] Implement `can_enter(net_pnl: Decimal, starts: int, cfg: StrategyDefinition) -> bool`. Require remaining budget of at least the run trigger plus estimated fees and slippage reserve. Profits cannot expand the original budget. Count unresolved attempts. Use actual reconciled charges once available. At −₹3,100, reject a second ₹2,500 risk allocation.
- [ ] Verify both replay and runner use this rule. Increasing reserves may reduce the allowed number of trades. Exclude inactive spot reward multiples from premium-only optimization.

### 2. Verify dated contracts before scaling downloads

- [ ] Extend `test_downloader.py` and add `test_expiry_map.py`. Cover interrupted downloads, duplicate rows, monthly replacement, holidays, the 2025 weekday change, historical lots and missing held strikes. Selection `downloader or expiry_map or rebuild_options`.
- [ ] Add `download_history(creds, db_path, start_date, end_date, *, strike_band=10)`. Preserve the capped diagnostic probe. Plan 30-day windows, pace requests, bound retries and resume only complete windows. Fetch one-minute spot and rolling calls/puts for ATM ±10, including required WEEK and MONTH data. Defer daily candles.
- [ ] Implement `session_contracts(start_date, end_date)` and `build_option_view(raw_rolling_df, spot_df, contracts_by_day)` using the pinned calendar and reference tables. Look beyond the requested end for the next expiry. Cross-check sample contracts against independent dated records. Calendar expectations alone cannot verify vendor series.
- [ ] Key prices by underlying, expiry, strike, right and minute. Deduplicate identical values, quarantine conflicts and spikes, preserve raw evidence. Missing entry or held-contract data must appear in coverage counts and block a verified result. Never switch strikes mid-trade.
- [ ] Validate March 2026 first, especially March 25, 27 and 30. Require evidence for the March 30 monthly contract. Expand toward five verified years only after the sample passes. Report incomplete history as diagnostic.

### 3. Align replay, costs and reports

- [ ] Add `test_premium_exit_order`, `test_gap_fill`, `test_mtm_first`, `test_1505_boundary` and `test_ambiguous_bar` in `test_portfolio_replay.py`. Selection `portfolio_replay or mvp_reporting or replay_regressions`.
- [ ] Update `run_portfolio_backtest` and its partitioned callers. Decide on closed spot bars only. Enter at the next available scheduled minute open with slippage. A missing expected bar is a coverage failure. Retain prior-session context across partitions and require complete prior high/low inputs for previous-day rules.
- [ ] From entry onward evaluate the actual held option. For one long leg, the first adverse threshold is the higher of the percentage stop and entry price minus ₹2,400 divided by units. Match RMS fee treatment. Process opening gaps first, then intrabar touches. If both levels remain possible, use stop first and count the ambiguity. Exit at 15:05 using the first available price at the cutoff, flag delays and never use later highs or lows to improve that fill.
- [ ] Reuse `option_round_trip_cost` with dated terms. Compare normal, increased-slippage and delayed/gap scenarios using documented assumptions. Show target-first sensitivity separately. Example at ₹100 entry and 65 units, a bar opening at ₹100 with high ₹145 and low ₹75 gives −₹1,300 versus +₹2,600 gross.
- [ ] Preserve CSV and JSON outputs. Generate a standalone `report.html` with equity, drawdown, monthly results, net expectancy, costs, exit reasons, incomplete trades and ambiguity counts. Save `run_manifest.json` with code, YAML, lockfile, calendar and input fingerprints, date range and fill assumptions. Compare premium-only against the previous spot baseline and a dual-exit research scenario on identical data before retiring legacy logic. Do not deploy either comparison mode.

### 4. Fix candle handling before connecting RMS

- [ ] Extend `test_bar_builder.py` with `test_two_live_closes`, `test_history_overlap_once`, `test_late_start` and `test_gap_persists`. Selection `bar_builder`. Two consecutive completed live minutes must both reach the consumer exactly once.
- [ ] In `live/runner.py`, normalize SDK history with `normalize_history(frame: pd.DataFrame) -> list[dict]`. Convert the timezone-aware timestamp index to epoch seconds, validate OHLC and exclude forming bars. Treat errors, empty required history and missing opening or prior-session windows as unavailable. Allow a legitimate pre-open start.
- [ ] Subscribe before history fetch and buffer ticks. Separate the backfill boundary from live completion tracking. Merge history and `newly_closed_bars` by timestamp, including a fresh minute that closed during startup and appears in both sources. Historical bars warm indicators only. Never recheck an emitted bar against a watermark it just advanced.
- [ ] Reject missing, malformed, future or stale timestamps. Check freshness again immediately before sending. Allow at most five seconds since candle close. Detect feed silence with a timer independent of ticks. A confirmed intraday gap or conflicting candle halts entries for the day, including after restart. Continue monitoring active exposure.

### 5. Persist decisions and recover safely

- [ ] Create `test_runner_state.py`. Simulate two processes, lost acknowledgements, crashes before and after send, corrupt storage and restart after a halt. Selection `runner_state`.
- [ ] Use existing `FileLock` for the full session and a small local SQLite journal in `live/state.py`. Key each intent by account alias, mode, IST date, strategy pair and signal minute. Save direction, decision ID, expected contract, status, RMS run ID, starts, net results and halt reason. Keep credentials out of artifacts.
- [ ] Commit the unique intent before calling RMS. Transition through `READY → INTENT → ACTIVE → EXIT_PENDING → FLAT`. A timeout, malformed reply, lost acknowledgement or interrupted intent enters `UNKNOWN`. Block both sides across later candles and restarts. Never automatically resend an uncertain start.
- [ ] Reconcile both IDs, runs, orders and positions before warm-up or recovery. Restore the exact owned run or halt and alert. Failed history must never abandon an existing position. Keep unresolved exposure across date rollover. Clear daily counters only after prior exposure is reconciled.

### 6. Validate the RMS integration

- [ ] Create `test_rms_client.py` from sanitized local response schemas. Test swapped IDs, config changes, a replacement run, missing fields, accepted zero fills, late fills, partial fills and rejection. Selection `rms_client`.
- [ ] Implement `RmsClient` in `live/rms_client.py` with `status(strategy_id)`, `runs(strategy_id)`, `orders(strategy_id, run_id)`, `events(strategy_id, run_id)`, `start(strategy_id, mode)` and `stop_owned(strategy_id, expected_run_id, mode)`. Use bounded requests, validate response shapes and detect truncated history. Normalize UTC instants before filtering by IST date and mode.
- [ ] At startup and before each start, validate both distinct batch IDs, sandbox mode, live disabled, scheduler off, NIFTY MIS, one correct BUY leg, nearest expiry, offset, lot count, risk units, stops and exit time. Require both IDs confirmed idle for entry. Reject conflicting external triggers and record the configuration snapshot.
- [ ] After start, verify run ID, mode, leg outcome, symbol, expiry, side, product and quantity. Resolve the actual symbol against instrument metadata. Record both strikes, both spot prices and latency. Permit at most one strike step of drift within Phase 1 scope. An unexpected expiry fallback or mismatch halts entries and requests controlled closure of the owned run.
- [ ] Classify orders using status and filled quantity together. Zero fills can be pending. On partial fills verify protection and remaining orders, block additional entries and escalate uncertainty. Before any stop recheck active mode and run ID. The installed stop route targets the current run, so dedicate the pair to one writer. Never blindly retry against a changed run.

### 7. Run the session and prove closure

- [ ] Create `test_runner_qualification.py` and extend `test_app_cli.py`. Test the checklist below with a fake clock, recorded responses and zero network access. Selection `runner_qualification or app_cli`.
- [ ] Implement `run_strategy_session(config_path, strategy_id, ce_rms_id, pe_rms_id, mode="sandbox") -> int`. Queue closed bars for one decision worker. Keep HTTP outside tick callbacks and shared locks. Check authentication readiness, clock drift, fresh feeds, risk, trade count and cutoff before dispatch.
- [ ] Periodically reconcile RMS and sandbox positions, including manual changes. Monitor both spot and RMS feed health. Publish a heartbeat for an independent supervisor. On outage or mismatch persist the halt and alert the operator. Test notification delivery and supervised restart. If RMS is unavailable, verify actual exposure and pending orders independently before intervention. Never assume software stops remain available during an outage.
- [ ] At 15:05 IST stop entries and reconcile scheduled square-off even with no ticks. Request a stop only for a confirmed owned run requiring it. Check pending exits before bounded retries. On shutdown preserve unresolved state and alert.
- [ ] Return 0 only when both runs are inactive, no open orders remain, net fills and position records agree at zero **per contract and product**, and no unresolved critical recovery errors remain. At 15:10 IST unresolved exposure requires exit code 2, a durable incident, an independent alert and continued operator or supervisor monitoring. Missing evidence is a failure. A flat halted session can still fail qualification.
- [ ] Write `recorded_spot_1m.csv`, `session_audit.jsonl`, `rms_orders.json`, `rms_runs.json`, `reconciliation.json` and `qualification.json` under a unique session directory. Preserve prior inputs, configuration, decision timestamps, rejected signals, option fill evidence and errors. Redact secrets.

### Task 8. Wire the CLI before qualification

- [ ] Test command help, invalid arguments, sandbox default, live refusal, exit codes and CSV fixture compatibility in `test_app_cli.py`. Selection `app_cli`. Wire the four commands listed below in `app.py` through `uv run --frozen python -m prism.app`. Keep existing paths available for regression checks until retirement.

## Qualification and release

### Gate 4A — Offline tests

Run the existing checks from the repository root in a clean Python 3.12 environment. Use a temporary data directory for mock commands. Each Q check must have a named test and an observable assertion.

```powershell
uv sync --frozen --python 3.12
$env:PRISM_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $env:PRISM_DATA_DIR
uv run --frozen pytest tests/option2 tests/probes -q
uv run --frozen python scripts/validate_dhan.py --mock
uv run --frozen python scripts/validate_dhan.py --dry-run
```

| ID | Required assertion |
|---|---|
| Q01 | SDK history, buffered overlap and normal live candles produce exactly the expected decisions. |
| Q02 | Simultaneous runners and repeated signals produce at most one start. |
| Q03 | Wrong mode, swapped IDs or changed configuration cause zero unauthorized starts or stops. |
| Q04 | Wrong expiry, side, quantity or excess strike drift halts entries and triggers ownership checks. |
| Q05 | Restart restores counts, active run and halt without resubmission. |
| Q06 | Pending, rejected, partial and late fills have distinct outcomes. |
| Q07 | Three minutes of silence halt entries even without a reconnect tick. |
| Q08 | Premium, MTM, gap, ambiguous and timed exits follow the documented model. |
| Q09 | CE and PE share the two-start budget, costs and remaining-loss checks. |
| Q10 | Cross-strike offsets, open orders or stuck exits at 15:10 fail closure and alert. |
| Q11 | Timeout, 5xx, failed status or unknown ownership blocks both sides until reconciliation. |

### Gate 4B — Market-data sandbox

- [ ] After 4A passes, use the tested OpenAlgo build with real Dhan market data and sandbox execution. Keep live disabled on both dedicated IDs. Verify isolation and account readiness before starting. Record 5–10 sessions including an expiry day and actual entry/exit observations. Extend the sample if key paths never occur.
- [ ] Require zero live orders, duplicates, unexplained exposure or unresolved exits. Replay identical recorded inputs and require 100% raw signal parity. Explain every difference between signals and submitted entries using the audit. Measure vendor candle differences, delays, strike drift, actual simulated fills and after-fee results separately. Spot CSV alone cannot prove option fill parity.
- [ ] Rerun affected checks after server, SDK, configuration or strategy changes. Keep live disabled pending a separate review of verified multi-year coverage, holdout and walk-forward results, drawdown, cost sensitivity, parameter stability, execution evidence and emergency procedures. No automatic promotion.

### Command reference

| Command | Purpose |
|---|---|
| `download --db PATH --start DATE --end DATE --band 10` | Resume validated data windows |
| `backtest --config PATH --db PATH --start DATE --end DATE --out DIR` | Run independent strategies. Preserve paired spot/options CSV fixtures and recorded spot signal replay. |
| `compare --run DIR` | Read saved reports, coverage and sensitivity results |
| `run --config PATH --strategy ID --ce-rms-id ID --pe-rms-id ID --mode sandbox` | Run one qualified configuration in simulation |

### Task 9. Retire duplication after qualification

- [ ] After replacement tests and 4B pass, retire superseded direct, batch, paper, export, planner and qualification paths in small commits. Preserve checks for isolation, contract evidence, recovery, costs and reproducibility. Search imports and deployment scripts before each removal. Update CI and README together, preserving offline probes until replacements pass.
- [ ] Run the full offline suite and confirm all retained CI jobs pass. Roll back by disabling new starts, reconciling positions and restoring the recorded baseline revision with its lockfile. Never replay pending intents on rollback.

**Deferred** — Daily candles until a rule needs them, exact-strike routing, broker-held protective orders, trailing stops, automatic gap repair, tick replay, concurrent strategies, multi-lot execution and custom order management. Revisit only when measured limitations justify the work.
