# OpenAlgo Analyzer hosting

Prism prepares the data, runs the backtest and exports the tested strategy. The exported file contains the same EMA or opening range rule with its frozen parameters. OpenAlgo owns scheduling, market access and logging. No Prism session, sidecar approval file or separate recorder is needed. This release records decisions only.

## Export and schedule

1. Select a prepared backtest run and review its comparison. Keep the source and configuration used for that run.
2. Run `./start.ps1 export --run run --strategy ema_nifty_1m --out release`. Use `orb_nifty_1m` for the opening range rule.
3. Upload only the generated `.py` file to **Python Strategies**. Keep `release.json` with the research run. The host needs Python 3.12, OpenAlgo 2.4.1 and the Python libraries listed in the receipt.
4. Enable Analyzer and choose the NSE schedule in IST. To capture the entire regular session start before 09:15 and stop after 15:30. A scheduled stop at a minute boundary can precede the decision for that minute.
5. Open **View logs** in OpenAlgo. Each JSON line contains the strategy ID, completed bar, signal or null, evaluation reason and decision availability time. OpenAlgo supplies `STRATEGY_ID`, `OPENALGO_HOST` and `OPENALGO_API_KEY`. Outside the host the script prints release metadata.

## Candle timing

Each decision uses the NIFTY NSE_INDEX one-minute broker candles from 09:15 IST through the most recently completed minute. Timestamps identify minute opens in UTC epoch seconds. A mid-session start uses earlier bars for context and waits for the next close. It never emits missed entries.

The script asks for broker history two seconds after the boundary to avoid an early provisional response. It excludes the forming bar, even when returned by the broker. No WebSocket receipt timestamps or local tick aggregation enter the calculation. Missing minutes, an unavailable feed, loss of Analyzer mode or a decision later than the existing five-second budget stop the script. Inspect the OpenAlgo log before restarting.

A broker may revise historical data. Compare the logged OHLC and decision fields with a backtest using the same session, source and parameters. The delay is an observed operating choice, not a finality guarantee. Backtest fill prices and strategy eligibility are separate from signal agreement.

For legacy tape replay use an explicit `--purpose offline` export. The default Analyzer script uses OpenAlgo logs directly.
