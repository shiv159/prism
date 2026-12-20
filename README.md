# PRISM

[![Offline checks](https://github.com/shiv159/prism/actions/workflows/checks.yml/badge.svg)](https://github.com/shiv159/prism/actions/workflows/checks.yml)

Offline research prototype for Spot-driven derivative strategies. **Gate 1 is on HOLD.** No Dhan credentials, order submission, cloud deployment or real market data are used.

[Resume the project — completed work, pending items and verification steps](docs/plans/2026-12-19-1611-feat-prism-contract-validation-plan.md#resume-here)

## Start the local application

With uv installed, open PowerShell at the repository root and run `./start.ps1`. Open http://127.0.0.1:8731 after the first synthetic session finishes. Stop the foreground server with Ctrl+C. For Linux run `uv run --frozen --python 3.12 python -m src.prism.app`.

Select ATM, OTM 1 or both, set capital, lots, reward/risk and slippage, then run a backtest. Saved runs survive restarts in PRISM_DATA_DIR/sessions. Export ZIP downloads the six mock files for the selected run. The chart defaults to the opening 75 minutes. Select the full session to include fee settlement. This single-user app binds only to loopback. No broker credentials are required.

For the same app on an OCI VM follow the [private installation guide](deploy/README.md). The workflow tests the app on ARM64 and does not provision OCI.

## Run the CLI locally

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

## Portfolio lab

Open [Portfolio](http://127.0.0.1:8731/portfolio) and select two to four distinct legs. Choose NIFTY ATM/OTM options, NIFTY/BANKNIFTY futures or enabled strategy revisions. A preset with two instruments exposes each as a separate choice. Choose positive whole percentages totaling 100%, at least two sessions, and a starting balance. The comparison uses one date range, one option dataset, and one slippage parameter in ticks. Futures use the built-in fixture. Template logic, filters, lots and individual risk limits remain in force. The experiment does not edit strategy settings.

OpenAlgo runs three scenarios on the same synthetic inputs.

- **Fixed** gives each leg its share of the starting account with separate capital pools. There is no daily rebalancing. Changing a percentage changes funding capacity, not order quantity.
- **Shared** lets each leg draw up to the full budget, subject to account cash and margin constraints. Both fixed and shared runs use the same account-wide caps. A cap of zero turns that account cap off.
- **Standalone** uses separate independent pools, each with the full initial balance and no account-wide caps. Compare the individual returns. Never add them together to represent one account.

The SDK supplies the account and leg metrics, correlations, P&L attribution, fees, order outcomes, 1,000 session resamples per account and four quick robustness checks per standalone leg. Short or inactive samples can produce undefined metrics or checks marked not judged. A rejected order and a strategy refusal are different SDK records. The dashboard preserves both.

Each comparison saves a settings snapshot and ZIP under PRISM_DATA_DIR/comparisons. Export includes JSON, order and trade CSVs, account curves, SDK tearsheets and robustness reports. Superseded or disabled revisions remain viewable. Select current enabled versions before running again. No capital is moved and no live orders are created.

## Simulation terminal

Open [Terminal](http://127.0.0.1:8731/terminal). The first visit prepares a paused NIFTY options simulation. Use **New session** for a combined futures simulation or an enabled saved strategy. Choose an available date, daily loss threshold and entry count. A saved limit may be tightened. Each session starts with fresh capital. The terminal runs one date without any parameter sweep.

- Start at 1× for one completed market minute per minute, or accelerate to 12×, 60× or 300×. Pause to step by one or fifteen minutes. Switching tabs pauses playback. Try March 10 with the default options session and advance to 09:36 IST to inspect the two opening positions.
- Inspect the native account curve, realized and open P&L, fees, free cash, margin, positions, orders and risk events. OpenAlgo can produce a risk exit fill without a submitted order ID. These rows say **SDK exit**. Account loss triggers use SDK risk P&L and can differ from fee-inclusive net P&L.
- Pause and choose **Exit & lock** to close one strategy and block it for the remainder of this session. **Halt & flatten** stops all strategies. Both ask OpenAlgo to execute at the next simulated open, verify the earlier records are unchanged and check the resulting positions. A halted session stays locked.
- Restore saved sessions with the upper-right selector. Refresh resumes paused at the last completed minute. The terminal stores full precomputed mock ledgers under PRISM_DATA_DIR/terminal. The browser and JSON export receive only elapsed marks and events. Include the terminal directory in local backups.

The simulated clock is browser-driven. The server uses OpenAlgo backtests on deterministic synthetic bars and reruns a session with exit instructions for manual interventions. This is a retrospective simulation with no live feed, network order path or broker credentials.

## Strategy manager and replay

Open [Strategies](http://127.0.0.1:8731/strategies) to create a named options or futures configuration. Choose **Save & run** to record its exact revision, then use **Open** in the comparison table. Duplicate a strategy to vary a single parameter. Uncheck Enabled and save to prevent further managed runs. Old results remain accessible. Edits replace the saved configuration, while each completed run retains its own snapshot. The standalone forms run independently of the saved rules.

- All filters apply together on entry. The time window is in IST. The optional EMA trend test requires price above the EMA for longs or below it for puts. A period of zero disables it. RSI and ATR use 14 one-minute bars. ATR is in points.
- Futures use OpenAlgo indicator registration and native entry times, including in parameter studies. Options use OpenAlgo indicators on the closed Spot prefix and the configured VIX range. Synthetic VIX is fixed at 16. No entry filter suppresses protective exits.
- Session replay displays the SDK account marks, cumulative P&L and contracts held during each minute. Select the date, scrub or play at 1, 5 or 30 minutes per second. Older futures results without minute data need a new run.
- The local library is in PRISM_DATA_DIR/strategies.json. Back up this file together with sessions. No strategy is scheduled or connected to a broker.

## Native OpenAlgo research

Visit [Futures research](http://127.0.0.1:8731/futures) after starting the local application. NIFTY and BANKNIFTY use March 2026 futures fixtures with deterministic seeds, eight warm-up sessions and 16 measured sessions. This separate long-only EMA example uses futures prices for both signals and execution. It does not validate Spot-to-futures parity.

- OpenAlgo provides the exchange calendar, EMA indicators, trade simulation, margin, per-day limits, fees, portfolio metrics and 1,000 session-resampling simulations. Both markets share account limits when selected together.
- For one market, enable nearby periods to run the SDK optimizer at the selected fast length and two bars either side. The two SDK walk-forward folds select on in-sample net profit. The main results still use the submitted settings.
- Export the OpenAlgo HTML tearsheet, trades and equity CSVs, and research JSON. History is separate from options runs. These very short synthetic series are for software tests only.

## Historical data and multi-session options

Visit [Data](http://127.0.0.1:8731/data) and choose **Backtest this dataset** to select the full sample. Set the inclusive trading dates in the options form or a saved ORB strategy. Existing single-day profiles default to March 10. The results include daily balances, per-strategy metrics and five-minute Spot candles. Hover or focus a candle to see precise option fills, and select it to seek to the end of that bar. This chart shows the full day for retrospective inspection.

- OpenAlgo supplies the 16-session calendar, four nearest NIFTY expiries, portfolio simulation, entry caps, daily loss exits, costs, performance and five-minute resampling. PRISM resets the opening range and latch daily and checks that each session ends flat. A loss threshold requests an exit and can be exceeded on fills. Zero disables a limit.
- Use CSV or Parquet exports as templates for trusted synthetic data only. Keep all columns in order. Use complete consecutive exchange sessions from March 2 through March 24, 2026. Each row must include a unique ascending IST minute start (YYYY-MM-DD HH:MM), Spot OHLC, VIX and ten option opening prices. The five strikes span 21900–22100 in steps of 50. Keep closes between 21926 and 22074, quotes above 5 and on a 0.05 increment. Use no more than 2 MiB per upload.
- Normalized imports live in PRISM_DATA_DIR/datasets, keyed by content. Include this directory in backups. Each run stores its own DuckDB snapshot and date range. All prices in the built-in chain are synthetic. The small universe is intended to test software behavior only.

## Inspect the options demo

Open mock/report.html under PRISM_DATA_DIR. Repeated runs replace the generated mock files. The CLI demo uses one synthetic IST session, two NIFTY opening-range strategies and a fixed expiry. It stores Spot and option fixtures in DuckDB, executes simulated decisions at the next open, applies slippage and SDK contract-note fees, and writes trades and equity to Parquet. OpenAlgo marks account equity at minute closes and settles contract notes per strategy. In the default mock run those charges sum to 234.36 versus 235.35 under the older combined note. Legacy results are retained. Slippage is entered in 0.05 increments for this option chain. A ZIP restore drill verifies all six files and opens the restored database.

PRISM supplies synthetic data, the closed Spot/VIX decision and strike rule, and mappings to the UI. The SDK accepts a declared option universe, so the former custom execution loop has been removed. The ten contracts each have a single synthetic quote per minute, represented as flat OHLC. Missing prices abort the replay. This demonstrates selection among known symbols only. It does not establish a live resolver or RMS compatibility.

The shadow JSON records hypothetical RMS actions against matching fixture contracts. This mapping has no order transport. A passing CI run establishes offline behavior only. The synthetic returns have no predictive value.

## Remaining validation

- M1 requires provider observations, independent exchange evidence and isolated server qualification. See [Gate 1](docs/evidence/gate-1.md).
- M2–M4 are provisional. Provider data, real margin behavior, independent calendar checks, speed targets and promotion remain open. Missing quotes stop the demo.
- M5–M6 include simulated order recovery, local backup verification and an isolated rollback rehearsal. Actual RMS recovery, provider sessions and OCI rollout remain unverified. No workflow deploys or trades.

See the [implementation plan](docs/plans/2026-12-19-1611-feat-prism-contract-validation-plan.md).

### Multi-year stress lab

Open [Stress](http://127.0.0.1:8731/stress) and choose NIFTY or BANKNIFTY, inclusive years from 2021 through 2025 and a seed (0–999). A five-year study can take over a minute. One study runs at a time. Saved results live under `studies` in the local PRISM data directory. The ZIP includes daily equity and trades for each scenario, the native robustness report and JSON results.

PRISM generates deterministic minute bars per session, with synthetic contract offsets and constant volume. OpenAlgo provides the calendar, expiry and lot records, rolling futures backtest, EMA signals, risk gates, costs, quick robustness checks and 1,000 session resamples. The lab validates traded sizes and expiry dates. Initial indicator warm-up can consume several weeks. Calendar hours and synthetic prices have no independent market validation.

The same EMA 10/40 strategy runs on 15-minute bars with ₹1,000,000 starting equity. Friction raises flat brokerage from ₹20 to ₹40 and slippage from one to three ticks. Late start moves the first permitted entry from 09:30 to 10:30 IST. Combined applies both. Four further scenarios use OpenAlgo bar delays for entries only, signal exits only, both (one bar each), and both (two bars each). A bar is 15 simulated minutes. These tests do not measure broker or network latency. The futures strategy checks working orders and position state before submitting signals and disables scale-ins. The stress preset also caps exposure at one lot. Each run validates every fill against dated lot sizes and rejects overlapping positions, mismatched exits and overnight holds. The ZIP includes orders and fills. Median decision-to-fill times exclude scheduler and risk exits. Re-run older studies to include these checks. Multi-year coverage is limited to this futures preset. Options continue to use the separate data manager. No API keys are needed.

### Multi-year options and walk-forward testing

Open [Options walk-forward](http://127.0.0.1:8731/walk). Choose two to five years in 2021–2025, a seed and the training window. Allow several minutes for five years. The study runs locally using synthetic NIFTY or BANKNIFTY prices, VIX and ten option streams per expiry. Only complete SDK sessions from 09:15 to 15:30 IST are used. The report lists excluded dates. Calendar dates and hours have no independent verification.

The existing opening-range strategy chooses CE or PE and a strike from closed spot bars. OpenAlgo supplies expiries, contract terms, execution, costs and the optimizer. Each expiry and year boundary starts a fresh ₹100,000 simulation with one lot, flat ₹20 brokerage and one tick of slippage. Net results are additive across windows. Cumulative losses can exceed a single window budget. These fixtures test mechanics only.

OpenAlgo's native walk-forward runner rejected expired option symbols in subsequent windows during testing. PRISM therefore combines native expiry-level optimization tables into annual scores. It chooses the highest net result from the previous year (rolling) or all prior years (expanding), before running the next year. Ties prefer ATM then lower reward/risk within a strike. The six settings cover ATM and one strike OTM at 1R, 2R and 3R. Annual sensitivity includes training years. The fixed comparison and parameter effects use only test years.

Saved studies are under the local data directory in `walks`. The ZIP includes a JSON report, sensitivity grid, annual selections and the selected out-of-sample trade ledger.

### Offline paper trading and order recovery

Open [Terminal](http://127.0.0.1:8731/terminal), create a session and choose **Enable paper trading** while paused. This mirrors elapsed OpenAlgo backtest fills and follows subsequent ticks. Prices, positions, costs and risk exits still come from the simulation. The paper panel shows mock confirmations. Export simulation includes this state.

The installed OpenAlgo SDK builds analyzer, sandbox strategy start, strategy stop and order-history requests. An in-process fixture handles them without HTTP, credentials or a broker route. Each visible round trip maps to one synthetic batch strategy and run. IDs, prices and responses are fixtures. Server RMS compatibility, account isolation, independent execution and broker recovery remain unverified.

To rehearse a lost acknowledgement, choose that fault before enabling or apply it before the next fill. Advance to an order, reload and choose **Reconcile orders**. PRISM saves a pending request before calling the fixture. The fixture saves its order book separately under the local terminal/paper directory. Recovery requires an exact completed order and never resubmits an uncertain request. A missing receipt, rejection, partial fill or history mismatch holds the paper mirror. Static unresolved fixtures remain held. Use a new session for a fresh rehearsal. A simulation halt alone cannot confirm paper closure.

### OpenAlgo mock server and streaming quotes

On the [Terminal](http://127.0.0.1:8731/terminal), select **Validate & stream**. The installed OpenAlgo SDK makes HTTP requests to a temporary fixture on an ephemeral 127.0.0.1 port. Seven checks cover sandbox mode, entry acknowledgement, fill details, order ID, stop acknowledgement, the matching exit and preserved entry history. An unexpected mode blocks the start request. This server implements a small subset of the protocol. An actual OpenAlgo server, RMS persistence, broker isolation and exchange feeds remain unverified.

After validation, the SDK authenticates to a local WebSocket fixture and subscribes to synthetic NIFTY, BANKNIFTY and INDIAVIX prices. The backend keeps 60 observations per symbol. The terminal reads snapshots every half second. The display is independent of paper trades and replay time. **Pause ticks** for three seconds to see a stale feed. Resume and use **Drop socket** to exercise SDK reconnect and subscription replay. **Disconnect** stops the shared process-wide feed. Closing the tab alone leaves it running until disconnected or the app exits.

No user credentials, remote hosts or broker routes are accepted. The HTTP probe bypasses environment proxies and the WebSocket test requires loopback to be excluded from proxying. The existing paper rehearsal uses its separate in-process fixture.

### Streaming paper execution and mock Dhan history

Open the [Terminal](http://127.0.0.1:8731/terminal) while disconnected. Choose one to four distinct NIFTY or BANKNIFTY legs using the built-in ATM, OTM and futures choices or enabled [saved strategies](http://127.0.0.1:8731/strategies). Set shared capital, daily loss and entry limits. Select **Stream & trade**. The default remains one ATM lot with ₹20,000 capital, a ₹1,000 loss gate and four entries. The stream uses the accelerated 10 March 2026 mock session and one tick of slippage. Saved lots, reward/risk, filters and leg limits apply. Profile edits after launch affect new sessions only. The replay controls are independent.

**Save & suspend** disconnects the feed while preserving paper exposure. Closing the browser alone leaves the server running. After suspension or an app restart, choose an unfinished stream and **Restore paused**. Verify the pinned profiles, holdings and order IDs before selecting **Resume ticks**. **Flatten stream** requests a simulated exit on the next complete batch. Confirm zero open positions and disconnect. The stream also ends when flat after its entry cap or the last supported entry window.

Each completed minute is saved locally with its input bars, profile revisions and ledger. Recovery checks the snapshot checksum, contiguous input times, replayed orders and positions, then reconciles paper ownership against the separate fixture book. An unresolved pending order holds recovery. Do not edit the files or start another run to repair a held order. Legacy streams without these checkpoints cannot resume.

The OpenAlgo quote callback needs three indices, ten dated option contracts per selected options market, and each selected futures contract for the same synthetic minute and delivery timestamp. Incomplete, duplicate, out-of-sequence and stale batches cannot advance the strategy. Each step uses OpenAlgo backtesting on the received prefix, including costs, one-tick slippage and risk gates. This repeats computation as the prefix grows. Prior fills must remain unchanged. The SDK can revise fee estimates after closing a trade. The local paper fixture reconciles visible fills under the stream/terminal data directory. Recovery always starts paused.

On the [Data page](http://127.0.0.1:8731/data), choose a March 2026 date range and **Import mock history**. Dhan SDK intraday and expired-options request builders call a local synthetic transport. NIFTY, a placeholder VIX identifier and rolling ATM offsets from −3 through +3 supply spot, VIX and option opens. The importer aligns timestamps, pivots by reported strike, validates complete sessions, and saves the ten fixed option series for backtesting. OpenAlgo supplies the session and expiry calendar. The stream uses the same mock adapter for options on its fixed session date. Futures add a separate 3,750-minute warm-up before the session. Imported files do not change the stream.

No provider access, real response schema, exchange entitlement, broker fills or live execution are validated here.


### Resumable archive, decision records and operations

On [Data](http://127.0.0.1:8731/data), select an index, year range within 2021–2025 and seed. **Build or verify archive** saves each expiry window in a separate transaction. Repeat the request after interruption. The March replay catalog remains separate. [Walk-forward](http://127.0.0.1:8731/walk) reads the same archive and reuses validated per-window OpenAlgo results when the input digest, selected parameters, model code and dependency versions match. Cache hits are reported separately. The benchmark always executes the SDK.

[Terminal](http://127.0.0.1:8731/terminal) reports per-owner exposure, shared margin, available cash, rejections and risk events. **Export decision log** saves the visible paper account configuration and decision records, including the previous spot close, order reason, SDK and paper references. A rejection does not have a filled paper receipt. The simulated futures and options price processes are independent.

[Operations](http://127.0.0.1:8731/ops) shows local alerts, unresolved paper sessions, mock rehearsal results and the latest benchmark. **Back up and verify** requires a disconnected feed and an idle workspace. The application copies known session, catalog, strategy, study and cache files into a local ZIP and checks a temporary restore. It excludes credentials, virtual environments, event logs and regenerable analytics databases. Treat the archive as private. See [operations and recovery](deploy/README.md).

Run from the repo root with the same PRISM_DATA_DIR as your app.

```powershell
uv run --frozen python -m src.prism.warehouse --market NIFTY
uv run --frozen python -m src.prism.warehouse --market BANKNIFTY
uv run --frozen python -m src.prism.rehearsal
uv run --frozen python -m src.prism.benchmark
uv run --frozen python -m src.prism.benchmark --full-grid --workers 10
uv run --frozen python -m src.prism.benchmark --native --workers 8
uv run --frozen python scripts/rehearse_release.py
```

The warehouse writes DuckDB spot, rolling, per-strike and request-hash relations in the archive directory. The rehearsal compares ten synthetic shadow sessions with five local paper sessions and performs restore checks. The benchmark commands are alternatives. The first runs one worker and stops the sweep after the first completed batch over budget. The second finishes all 266 windows with ten local processes. Set `--workers` from 1 to 16 to suit the host. Parallel timed runs include pool startup and shutdown, so work in flight can extend elapsed time beyond 45 seconds. All modes reuse verified input batches and compute fresh results.

The third command runs the full five-year mock NIFTY ORB benchmark using the native engine in OpenAlgo 2.4.1. This opt-in path groups settings with identical dated orders within each expiry. It uses internal SDK interfaces and stops on unexpected fills or a different SDK version. Use the second command for the public SDK reference. It saves a complete sweep as `benchmark-public.json`. When that file exists, the native command checks all 200 totals and trade counts before publishing. A mismatch leaves the previous dashboard report intact. Without a reference the dashboard labels the run unverified. See [profiling and measured limits](docs/evidence/offline-operations.md#benchmark-reproduction).

The memory estimate sums sampled process peaks within each phase and reports the larger sum.

Open [Operations](http://127.0.0.1:8731/ops) after a full sweep to inspect and download all 200 mock settings. The latest completed benchmark command replaces `benchmark.json`, including when a timed sweep ends early. Totals sum independent expiry windows with INR 100,000 starting capital each. Walk-forward studies use up to four worker processes for new windows within one year, then select the following year's parameters after all results arrive.

Release rehearsal needs the current Git commit and its parent. It uses a temporary directory and an ephemeral local port. None of these steps qualifies an external sandbox.
