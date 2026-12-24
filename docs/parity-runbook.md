# Offline parity runbook

Keep the original research run, sanitized hosted tape and complete sandbox snapshot read-only. Work in a private directory and choose a fresh output path per check. No command here connects to a broker or authorizes a start.

```powershell
uv run --frozen python -m prism.app parity bars --left left.json --right right.json --out bars-check
uv run --frozen python -m prism.app parity replay --run RUN --strategy orb_nifty_1m --events events.jsonl --out replay-check
uv run --frozen python -m prism.app parity execution --events events.jsonl --rms snapshot.json --run RUN --out execution-check
```

## Preparing evidence

For saved history snapshots, an optional `available_at` column is the observed publication time in UTC epoch seconds, regardless of the source timestamp unit. The bar report gives p95, p99, missing counts and counts beyond five seconds for each source. Keep missing publication times null. A bulk retrieval timestamp cannot establish original publication time.

Use one release and one complete hosted session per tape. Preserve the evidence writer's sequence, metadata, decisions, gates, acknowledgements and completion digest. Use the matching research directory with manifest.json and comparison.json. Only trades in evaluated IST sessions are compared. Other sessions appear in exclusions. A different research run cannot stand in for the one bound to the release.

The snapshot is a normalized offline JSON object. The synthetic example in [test_parity_execution.py](../tests/option2/test_parity_execution.py) defines the interchange format. A raw SDK response may lack required evidence. Verify completeness, page boundaries, ownership and timestamps against the original exports before normalization. Do not fill missing data with assumptions.

- Copy the verified origin_run_id, strategy_id, config_fingerprint, release_digest and host_script_id from the release record. Include server_revision, sdk_revision, owner hosted, mode sandbox and complete true only when verified.
- Include arrays runs, orders, fills, positions and events. Link every row with rms_strategy_id and rms_run_id. Include contract on each non-event row with underlying, expiry, strike, opt_type, quantity, lot_size, tick_size, exchange and product.
- Runs need decision_id, expected_contract, session_date, owner, mode, status, start_ts, exit_reason, gross_pnl, costs and net_pnl. Orders need order_id, action, quantity, filled_quantity and status. Fills need fill_id, order_id, action, quantity, price and ts. Use epoch seconds and rupees. Positions carry signed quantity. Events must document owned and resolved flags.
- Keep observed bid and ask on decisions and fills when available. A null quote means spread was unmeasured. Acknowledgements never substitute for fills.

## Disposition

Inspect qualification.json and report.md together. Exit 0 covers the requested execution comparison only. Exit 1 means failed or incomplete evidence. Exit 2 indicates an invalid invocation or output path. Existing reports are preserved.

Review A for input shape, B for candle differences against preselected tolerances and C for every eligible signal including no-signal minutes. These remain UNMEASURED in execution-only output. Review D for fixed-contract identity and E for order linkage, exposure and rupee reconciliation. A gate or one-sided trade requires review. Dynamic ATM experiments need separate evidence and cannot replace fixed-strike results. Investigate latency, adverse slippage, spread, fees and exit differences before interpreting any P&L gap. Runtime Analyzer prices cannot reconstruct historical fills.

A failed comparison flags the entire input session for review. Empty samples cannot pass. Preserve failed evidence. Repeat affected checks after changes to rules, feed, adapter, contract policy, RMS configuration or server/SDK build. Require separate authorized observation, sandbox validation and operator review. No report grants promotion or live authority.
