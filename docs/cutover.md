# Runtime ownership

Prism owns historical research, backtests, comparisons and standalone Python export. OpenAlgo owns scheduling, candle retrieval, Analyzer sandbox execution and run logs. An exported Analyzer strategy fails closed unless the local OpenAlgo API reports Analyze mode.

Prism no longer starts, approves or monitors strategy sessions. Old OpenAlgo schedules and strategy records are external host state; inspect and manage them in OpenAlgo rather than through Prism.

Live execution is not supported by this workflow. Keep the OpenAlgo server in Analyze mode when running an exported order-enabled strategy. Use `--purpose offline` for a file that cannot connect to the broker or place orders.
