# OpenAlgo Analyzer hosting

Prism prepares the data, runs the backtest, compares results and exports a standalone strategy. OpenAlgo owns scheduling, market access and logging. Prism does not need to remain running and does not keep a separate approval or tracking process.

## Export and schedule

1. Select a prepared backtest run and review its comparison. Keep the source and configuration used for that run.
2. Run `./start.ps1 export --run run --strategy ema_nifty_1m --out release`. Use `orb_nifty_1m` for the opening range rule. The default Analyzer export records decisions for research runs. Use `--purpose offline` to create a decision/replay file without broker access or order execution.
3. Upload only the generated `.py` file to **Python Strategies**. Keep `release.json` with the research run. The host needs Python 3.12, OpenAlgo 2.4.1 and the Python libraries listed in the receipt.
4. Keep OpenAlgo in **Analyze** mode and choose the NSE schedule in IST. Never use **Live** mode with this export. To capture the entire regular session start before 09:15 and stop after 15:30. A scheduled stop at a minute boundary can precede the decision for that minute.
5. OpenAlgo supplies `STRATEGY_ID`, `OPENALGO_HOST` and `OPENALGO_API_KEY`. Check the [RMS binding](rms-binding.md) and the release receipt. Only exports bound to an explicit sandbox session and dedicated RMS pair can start simulated orders.
6. Open **View logs** in OpenAlgo. Each JSON line contains the strategy ID, completed bar, signal or null, evaluation reason, decision availability time and any RMS start result.

## Candle timing

Each decision uses the NIFTY NSE_INDEX one-minute broker candles from 09:15 IST through the most recently completed minute. Timestamps identify minute opens in UTC epoch seconds. A mid-session start uses earlier bars for context and waits for the next close. It never emits missed entries.

The script asks for broker history two seconds after the boundary to avoid an early provisional response. It excludes the forming bar, even when returned by the broker. No WebSocket receipt timestamps or local tick aggregation enter the calculation. Missing minutes, an unavailable feed and loss of Analyzer mode stop the script. Sandbox decisions exceeding five seconds are suppressed. A runner can continue only if state remains reconstructible. Inspect the OpenAlgo log before restarting.

A broker may revise historical data. Compare the logged OHLC and decision fields with a backtest using the same session, source and parameters. The delay is an observed operating choice, not a finality guarantee. Backtest fill prices and strategy eligibility are separate from signal agreement.

Offline tape replay uses `--purpose offline`.
