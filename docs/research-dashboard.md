# Prism Research dashboard

The research launcher serves the Vite dashboard and local API on [127.0.0.1:18765](http://127.0.0.1:18765). From the research worktree, run:

```powershell
./scripts/start-research.ps1
```

Set `PRISM_RESEARCH_DIR` before launch to use a different data folder. The default is `C:\trading\prism-research`. The launcher keeps its Python environment, downloads, snapshots, job records, backtests and releases there. **Import local cache** opens the source cache read-only. To import another local source, set `PRISM_IMPORT_DB`, `PRISM_RESEARCH_EXPIRY_CSV` and `PRISM_RESEARCH_TERMS_CSV` before launching.

## Try the March pilot

1. Open **Data Manager** and import the cache. Wait for the snapshot job to complete.
2. In **Backtest Studio**, choose the snapshot and select March 2, 2026 for both dates. Run **EMA Crossover** (`ema_nifty_1m`) or **EMA Crossover · Python** (`ema_cross`).
3. Open **Results & Export** to inspect the run evidence and click a trade to see the spot and option candles.
4. Expand **Export to OpenAlgo Analyzer** and select **Prepare Analyzer export** for a completed replay that supports export. Select **Download Python strategy** and upload the file manually in OpenAlgo Analyzer. The local `/api/v1/exports/{id}/script` endpoint verifies the script checksum before serving the file and surfaces any error inline on the dashboard. Orders and live mode are disabled.

The original March snapshot lacks two dated contract terms. A separate snapshot contains them and is labeled **Repaired snapshot** in Data Manager when its repair receipt is present. March 27 still has four missing opening minutes in 13 saved rolling option series. The verified March YAML candidate windows begin later where those series are used. Keep the raw gaps visible even when candidate windows and replay pass.

## Research settings

- A snapshot records checksummed monthly Parquet files and dated evidence. Import again after updating a source to create a new version. Runs retain their input snapshot ID and exact strategy settings. Imported months and row counts describe what was copied. Candidate coverage reports the required YAML strategy windows, while Python checks its required option candles during replay. The replay status records whether it ran to completion.
- For Python strategies, declare tunable values in a literal `PARAMS` dictionary. The experiment stores a separate strategy copy for each setting. Try **EMA Crossover · Tunable** (`ema_tunable`) by entering `5,9` in **Fast EMA period values** and `15,21` in **Slow EMA period values** in the parameter grid.
- Open **Experiments** to set the metric weights and minimum requirements. Walk-forward uses 60 full months. It tests eight consecutive quarters after the initial two-year training window. The final year stays sealed unless selected explicitly and every forward fold completes with an eligible training variant. Experiment drawdown uses closed-trade equity for both engines. Monthly consistency includes expected trading months with no closed trades. The YAML run report still provides its separate mark-to-market risk metrics.
- Python research can select a strike by target premium, calculated delta or recorded delta. The recorded source requires `delta` and `delta_ts` columns in the imported option table. Use signed spot delta and UTC observation epoch seconds. Calculated delta uses Black–Scholes with zero yield, a configurable annual rate and IV in percentage points. Invalid inputs fail the run. Selection requires all observed, verified strikes in the chosen band. Dynamic selectors have no Analyzer export.
- The research calendar lists excluded sessions. To opt in, open Special sessions and enter each date with entry, exit and square-off cutoffs. Prism checks each date against the exchange calendar. Missing regular sessions remain data gaps.

Download preview counts calendar-eligible requests and consults available request checkpoints. Download coverage reports sparse series separately from successful requests. Restarting a job resumes missing requests at batch checkpoints. A cached response with gaps remains in the coverage report until independent minute-level evidence supports a repair.

The five-year pipeline requires licensed matching market history and independent dated evidence. Real five-year scale measurements and external-provider verification are still pending.

## Strategy validation

Open a completed backtest or experiment in Validation Lab and select **Run validation**. A walk-forward report includes a common four-year replay across the strategy family and the saved rolling training windows. The final year remains sealed until you explicitly evaluate it. A short dataset can still produce execution stress and performance results. Each statistical check shows why it lacks evidence when it cannot produce an estimate.

The research root stores trial receipts under `trial-registry`, daily return evidence beside completed runs and the global thresholds and simulation settings in `validation-profile.json`. A report preserves the profile version it used. Daily strategy returns use net profit on the date a trade closes, divided by starting capital. A verified session without a close has a zero return.

White's Reality Check uses zero as its primary benchmark and shows NIFTY and risk-free comparisons when the full window is covered. The NIFTY comparison uses daily spot closes from the same snapshot and includes overnight exposure. To supply a risk-free series, place `risk-free-daily.json` in the research root's `evidence` directory. Provide a JSON object keyed by ISO trading date with historical daily return fractions. A yield quoted on an annual basis needs to be converted before use.

The **Statistical Evidence** tab shows within-family results. Weighted and Sharpe PBO use the same block splits and report how many splits each can rank. A conditional result from partial evidence carries a warning. Validation thresholds are advisory. Download a JSON report from Validation Lab for the exact figures, evidence counts and profile settings.
