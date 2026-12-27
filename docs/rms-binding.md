# OpenAlgo RMS ownership

The Python host evaluates signals. OpenAlgo Strategy RMS owns entry orders, positions, exits and run history. Prism keeps no order database in the export.

Candidate selection and sandbox execution are separate. The default Analyzer export records decisions. To enable simulated orders for one IST date, append `--sandbox-session YYYY-MM-DD --rms-ids CE_ID PE_ID` to the export command. Legacy YAML exports support only ATM premium exits with nearest verified expiry. Drop-in Python plugin exports also check the plugin's validated strike (`ATM`, `ITM1..50`, `OTM1..50`), lots (`1..50`), stops/targets, trailing stops and `lock_profit` (including a `0` gross breakeven floor); see [python-plugins.md](python-plugins.md). Check the receipt for the date and pair. Neither the date nor the IDs can be overridden by environment variables. Outside the session the script exits before contacting the broker.

Bind two dedicated stopped batch strategies per rule. Use one scheduled producer and no competing manual starts, webhooks or other producers. The API cannot atomically lock the pair.

For legacy YAML exports, configure one weekly ATM NIFTY buy leg per side, MIS market, one lot, 20% stop, 40% target, INR 2400 overall stop, 15:05 exit, no internal entry schedule and live disabled. For plugin exports, match the Python file's `RMS` dictionary and leave `daily_loss_limit_inr` unset (`None`) on both strategies (hosted preflight rejects an independent OpenAlgo daily loss limit because `max_daily_loss` governs combined CE/PE entries). Check dated contract terms separately. The host checks both configurations and their run history, counts starts and reserves loss across both sides. Incomplete history or an ambiguous response requires operator review. Never retry an uncertain start.

Use OpenAlgo runs, orders and events to compare actual contracts, entry and exit times, reasons and fills. RMS resolves ATM at start and monitors ticks. Prism chooses the strike at bar close and models next-open fills and intrabar extremes. A matching signal cannot establish fill parity. Keep promotion on hold pending independent validation.
