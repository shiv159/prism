# Drop-in Python strategies

Put one reviewed Python file per strategy in `strategies/`. The filename can differ from the ID. Use [ema_cross.py](../strategies/ema_cross.py) for indicator calculations or [momentum.py](../strategies/momentum.py) for a strategy that also remembers state and checks positions. Use [ema_tunable.py](../strategies/ema_tunable.py) or [orb_nifty_1m.py](../strategies/orb_nifty_1m.py) to experiment with a parameter grid.

## Run a local example

Run these commands from the Prism project root. Use fresh output directories. The preparation example uses the verified March evidence on this computer. For other dates, choose matching evidence files. If you have an existing verified manifest, skip preparation.

```powershell
$data = "C:\trading\prism-data"
$evidence = "$data\evidence\march-2026-verified"
$work = "$data\runs\example-$(Get-Date -Format yyyyMMdd-HHmmss)"

./start.ps1 strategies list
./start.ps1 validate --strategy momentum
./start.ps1 data prepare --database "$data\market.duckdb" --start 2026-03-02 --end 2026-03-02 --expiry-registry "$evidence\expiry-registry-march-2026.csv" --contract-terms "$evidence\contract-terms-march-2026.csv" --out "$work\prepared"
./start.ps1 backtest --strategy momentum --prepared "$work\prepared\manifest.json" --out "$work\run"
./start.ps1 compare --run "$work\run"
./start.ps1 export --strategy momentum --run "$work\run" --out "$work\release"
```

For a different folder, pass `--plugins PATH` to list, validate, backtest and export. Run each plugin separately with the same prepared data for a comparison. The singular `--strategy` selects a Python plugin. Supply only account, execution and route settings in `config/execution.yaml`.

## Write a strategy

Use a unique string ID and version, a literal RMS dictionary and exactly one of the three entry points. This generator example checks the last two completed five-minute candles once per five-minute interval.

```python
STRATEGY = {"id": "five_minute", "version": "1.0"}
RMS = {"lots": 1, "strike": "ATM"}
PERSISTENT_STATE = {"last_side": None}


def run(runtime):
    while True:
        side = None
        if runtime.now.minute % 5 == 0:
            bars = runtime.client.history(interval="5m")
            if len(bars) >= 2:
                change = bars.close.iloc[-1] - bars.close.iloc[-2]
                if change != 0:
                    side = "CE" if change > 0 else "PE"
        if side == runtime.state["last_side"]:
            side = None
        if side:
            runtime.state["last_side"] = side
        yield side
```

| Entry point | How to use it |
| --- | --- |
| `calculate_signals(df)` | Return a side, a Series or a DataFrame with a signal column. Prism reads the last row. |
| `evaluate(client, df, state, now)` | Mix calculations, SDK reads and state. Return one decision per completed minute. |
| `run(runtime)` | Own the loop and yield once per completed minute. Read runtime.df, runtime.ts, runtime.now, runtime.client and runtime.state. |

A decision is `"CE"`, `"PE"` or `None`. A signal does not confirm an execution. The frame covers completed NIFTY candles from the session open. Columns are open, high, low, close, volume and ts. The timestamp is the minute open in UTC epoch seconds. The clock gives the close in IST. Each session starts a fresh runtime. Use the supplied clock and completed bars in place of sleeps and wall-clock checks.

Discovery reads literal declarations without running the file. Validation checks syntax, entry signatures, supported imports, restricted calls/attributes, some literal lookahead patterns and RMS fields. Ordinary local variable names such as `query`, `load` and `save` and pandas expressions such as `df.query(...)` are allowed under the trusted-plugin model. Runtime checks verify the data actually requested. Use reviewed code only. Python executes in the host process and static checks cannot provide isolation (pandas expression evaluation is not sandboxed). Supported imports include pandas, numpy, `from openalgo import ta` and selected standard library modules. See [the runtime](../src/prism/plugin_runtime.py) for the exact list. Standalone scripts that read CSVs, construct broker clients or submit orders require adaptation.

## Read methods and historical limits

- `client.history(interval="5m")` returns complete same-session buckets anchored at 09:15 IST. Date arguments (`start_date`/`end_date`) must be omitted or match the active `YYYY-MM-DD` IST session date; cross-session requests are rejected rather than truncated. Local resampling supports custom minute intervals (for example `4m` or `7m`) that OpenAlgo's REST `history` endpoint rejects directly. Specify an option symbol and exchange NFO for contract data. Historical option fields include OI and IV where recorded. Check host field availability before relying on either.
- Missing option volume stays `NaN` during resampling (including partially missing buckets), and missing closing `oi`/`iv` observations also stay `NaN` rather than carrying forward earlier values. NIFTY spot index volume is filled with `0` when absent from index feeds, so avoid relying on spot index volume.
- `client.optionchain()` uses the nearest verified expiry in replay. Rows cover observed strikes only. Either leg can be missing. The historical snapshot uses completed bars, not tick-level bid and ask quotes. Hosted SDK responses can have additional or missing fields.
- `client.quotes(symbol="NIFTY", exchange="NSE_INDEX")` requires explicit `--approximate-quotes` in backtests. The proxy uses completed prices. OpenAlgo supplies current quotes when hosted.
- `client.positionbook()` and `client.funds()` see the simulated account locally. Hosted reads can include other account activity. Use a dedicated Analyzer account or filter unrelated positions.
- `client.strategyruns()` and `client.strategystatus()` refer to the simulated pair locally and require a bound CE/PE pair on the host. Use `strategy_id="CE"` or `"PE"` to select a side. A log-only export without IDs cannot read RMS history.
- Missing required option candles stop replay. A partial chain cannot establish complete market totals. No historical tick feed, market depth or external API fallback is supplied.

## RMS settings

The first release models single-leg weekly NIFTY option buying. `RMS = {}` uses these defaults. All settings belong in the Python file.

```python
RMS = {
    "strike": "ATM", "lots": 1,
    "stop_loss_pct": 20, "target_pct": 40,
    "entry_until": "15:00", "exit_at": "15:05",
    "max_trades_per_day": 2, "overall_stop_loss": 2400,
    "max_daily_loss": 5000, "fee_reserve": 100, "slippage_reserve": 0,
    "trail_x": 0, "trail_y": 0, "lock_profit": None,
}
```

Use ATM, ITM1 through ITM50 or OTM1 through OTM50 subject to available contracts. Limits match OpenAlgo Strategy RMS: `lots` from `1` to `50`, `0 < stop_loss_pct < 100` (a 100% long-option stop yields zero, which OpenAlgo treats as absent), `0 < target_pct <= 100`, and `0 <= trail_x, trail_y <= 100`. Stops, targets and trails use percentage points of premium. A positive `trail_x` with zero `trail_y` sets a continuous gap. A positive `trail_y` selects steps (replay warns when `trail_y > trail_x`, since OpenAlgo updates the peak before evaluating the stop and can clamp immediately at the peak). An example aggregate profit lock in rupees is `{"mode":"lock_and_trail", "if_profit_reaches":1000, "lock_profit":500, "trail_step":500}`. Use mode `lock` and omit `trail_step` for a fixed floor. Prism enforces `0 <= lock_profit < if_profit_reaches`; setting `lock_profit` to `0` models a gross breakeven floor before fees and slippage. The runtime enforces daily entry limits and reserves across both sides. Leave OpenAlgo's per-strategy `daily_loss_limit_inr` unset (`None`) on both dedicated batch strategies so `max_daily_loss` remains the single daily-loss guard; hosted preflight rejects non-null values. OpenAlgo RMS owns the actual sandbox orders, stops and exits.

## Read the results

Prism fills at the next observed minute open with slippage, tracks the selected contract and applies fees. The primary price path visits the low before the high to prioritize existing stops. The alternative visits the high first. Both rerun strategy state independently. Low-first can give a better result when trailing stops engage later. Neither scenario establishes tick order.

Inspect `comparison.json` for net P&L, trade count, assumptions and sensitivity, `result.json` for decisions and trades, and `tape.json` for recorded inputs. Keep the run private because the tape contains strategy data. Export verifies code and evidence hashes and compares timestamped signals against a standalone replay. If the plugin or Prism source changes, repeat the backtest.

## Host the tested version

Upload just the generated Python file in OpenAlgo Python Strategies. Keep `release.json` with the run. Default Analyzer exports log signals with orders disabled. Schedule before 09:15 IST and stop after 15:30. Keep Analyzer enabled. Live execution is disabled. No changes to OpenAlgo source are required.

Prism verifies replay with its research environment. The uploaded runner checks
the declared OpenAlgo host versions at startup. A successful tape comparison
verifies decisions for recorded inputs.

For a replay-only file add `--purpose offline`. Run either generated file with `--replay PATH_TO_TAPE` to check the original inputs offline.

Sandbox execution requires a separate Analyzer export with `--sandbox-session YYYY-MM-DD` or `--sandbox-recurring`. Set up two dedicated batch strategies manually and match the file's RMS settings on both. Read the [binding guide](rms-binding.md) for the existing pair model. Plugins also check the selected strike, trailing and profit-lock settings. Avoid other producers. The script refuses unverified starts, changed settings and unrecoverable gaps in sandbox state.

The hosted runner uses `~/.prism/plugin-host.sqlite3` under the account running OpenAlgo. It saves the explicitly declared JSON keys and runtime checkpoints separately from RMS trade history. Restored state keys are validated against `PERSISTENT_STATE` before the first step. Log-only restarts restore declared state and reset generator locals. Sandbox restarts reconstruct generator locals by replaying every completed minute and verify the saved state and candle digest before enabling fresh entries. If a pre-dispatch check (Analyzer mode or freshness) fails before `strategystart` is invoked, `pending` is cleared while keeping `ts` and `state` committed. If a timeout, crash or unacknowledged response occurs after dispatch, `pending=1` remains locked: inspect the RMS run and logs before taking any action. Do not retry blindly.

## Recovering during the session

Sandbox replay never starts an RMS run. It uses only completed candle prefixes and recorded responses to the exact SDK requests in order. Missing historical account, quote or chain observations stop recovery. Option history is cached per symbol during replay and refreshed for each new decision minute. Never delete a checkpoint to bypass a pending start. Earlier releases without a candle digest cannot establish restart parity for an existing checkpoint.

The plugin checkpoint database stores account and market observations locally. Keep it private. No recorded data is forwarded to OpenAlgo during replay.

If an open position only vetoes entry, set `"require_flat_account": true` in STRATEGY. Momentum 1.1 demonstrates this pattern. The direction update happens independently of the veto. The runtime checks positions on every new signal and suppresses the entry if any position is nonzero. Unavailable account data blocks execution. During recovery, no entry is possible and this veto needs no invented account history. Keep actual state-dependent account reads inside the plugin, where missing evidence blocks recovery.

For an upload intended to run across regular NSE sessions, add
`--sandbox-recurring` to the export command. Use a dedicated,
live-disabled CE/PE pair and one scheduled upload for that pair. Re-export after
strategy or settings changes and keep the trusted receipt locally. Review
[RMS binding](rms-binding.md) for cross-day recovery.
