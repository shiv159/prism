# OpenAlgo RMS ownership

The Python host evaluates signals. OpenAlgo Strategy RMS owns entry orders, positions, exits and run history. Prism keeps no order database in the export.

Candidate selection and sandbox execution are separate. The default Analyzer export records decisions. To enable simulated orders for one IST date, append `--sandbox-session YYYY-MM-DD --discover-rms` or `--sandbox-session YYYY-MM-DD --rms-ids CE_ID PE_ID` to the export command. Legacy YAML exports support only ATM premium exits with nearest verified expiry. Drop-in Python plugin exports also check the plugin's validated strike (`ATM`, `ITM1..50`, `OTM1..50`), lots (`1..50`), stops/targets, trailing stops and `lock_profit` (including a `0` gross breakeven floor); see [python-plugins.md](python-plugins.md). Check the receipt for the date and pair. Neither the date nor the IDs can be overridden by environment variables. Outside the session the script exits before contacting the broker.

Bind two dedicated stopped batch strategies per rule. Use one scheduled producer and no competing manual starts, webhooks or other producers. The API cannot atomically lock the pair.

For legacy YAML exports, configure one weekly ATM NIFTY buy leg per side, MIS market, one lot, 20% stop, 40% target, INR 2400 overall stop, 15:05 exit, no internal entry schedule and live disabled. For plugin exports, match the Python file's `RMS` dictionary and leave `daily_loss_limit_inr` unset (`None`) on both strategies (hosted preflight rejects an independent OpenAlgo daily loss limit because `max_daily_loss` governs combined CE/PE entries). Check dated contract terms separately. The host checks both configurations and their run history, counts starts and reserves loss across both sides. Incomplete history or an ambiguous response requires operator review. Never retry an uncertain start.

Use OpenAlgo runs, orders and events to compare actual contracts, entry and exit times, reasons and fills. RMS resolves ATM at start and monitors ticks. Prism chooses the strike at bar close and models next-open fills and intrabar extremes. A matching signal cannot establish fill parity. Keep promotion on hold pending independent validation.

## Analyzer checks in Prism

Use the same local OpenAlgo instance as the Python host. The commands read OPENALGO_HOST and OPENALGO_API_KEY from the process environment. They require Analyze mode and never toggle it. Keep credentials out of scripts, receipts and logs.

Create two sandbox-only batch strategies once per rule in the Strategies wizard. Name them exactly Prism_<strategy ID>_CE and Prism_<strategy ID>_PE. Configure each as above with no independent daily loss limit. The pair command checks names only. Export validates settings, status and history before binding the IDs. The ordinary export still defaults to log-only.

~~~powershell
./start.ps1 analyzer pair --strategy ema_cross
./start.ps1 export --run run --strategy ema_cross --sandbox-session YYYY-MM-DD --discover-rms --out release
./start.ps1 analyzer verify --strategy-id 3 --run-id 42
~~~

Use the actual IST session date, a current tested run and the IDs printed by the host. Pair ownership is local to the host user for one date, stored under ~/.prism. Competing Prism processes on that account cannot share a leg. Other machines, accounts, webhooks and manual starts remain outside that lock. A full run history page must be newest-first and reach before today's session. Changed settings or an uncertain dispatch require inspection.

A background observer checks fills and risk events after a start and reattaches to the latest recorded run on restart. The verify command is read-only. A passing report requires matching filled entry and exit quantities for one position, a terminal sandbox run, an RMS exit reason and stopped strategy. An unresolved report is never permission to retry an order.

### One-shot sandbox diagnostic

Create Prism_smoke_CE and Prism_smoke_PE separately using the defaults (weekly ATM NIFTY buy, one lot, MIS market, percent 20/40, overall stop 2400, no scheduler, no independent daily loss limit, entry 09:15). Set both exit times to the same short test exit. Never bind this pair to a normal rule. Keep other strategies that depend on account-wide positions isolated during the diagnostic.

For example, between 14:46 and 14:49 IST on an eligible session with both exits configured for 14:52, run the following once with the actual date.

~~~powershell
./start.ps1 analyzer smoke --sandbox-session YYYY-MM-DD --side CE --exit-at 14:52
~~~

This starts a simulated trade. The exit must be two to five minutes after the next close and no later than 15:01. Prism validates the next fresh candle and uses a durable daily marker before dispatch. Inspect any failure in OpenAlgo before taking further action. The diagnostic checks the execution path. Only a natural signal proves that the deployed rule chose to enter.

Run the deterministic offline scenarios with `python -m pytest tests/test_analyzer_scenarios.py` from the locked environment. They require no market access or broker credentials.
