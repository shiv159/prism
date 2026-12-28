# OpenAlgo RMS ownership

The Python host evaluates signals. OpenAlgo Strategy RMS owns entry orders, positions, exits and run history. Prism keeps no order database in the export.

Authorize sandbox orders explicitly at export. For Python plugins the runner
validates strike, lot size, exits, and any trailing or profit-lock settings.
YAML releases support ATM premium exits with nearest verified expiry.

Bind two dedicated stopped batch strategies per rule. Use one scheduled producer and no competing manual starts, webhooks or other producers. The API cannot atomically lock the pair.

For legacy YAML exports, configure one weekly ATM NIFTY buy leg per side, MIS market, one lot, 20% stop, 40% target, INR 2400 overall stop, 15:05 exit, no internal entry schedule and live disabled. For plugin exports, match the Python file's `RMS` dictionary and leave `daily_loss_limit_inr` unset (`None`) on both strategies (hosted preflight rejects an independent OpenAlgo daily loss limit because `max_daily_loss` governs combined CE/PE entries). Check dated contract terms separately. The host checks both configurations and their run history, counts starts and reserves loss across both sides. Incomplete history or an ambiguous response requires operator review. Never retry an uncertain start.

Use OpenAlgo runs, orders and events to compare actual contracts, entry and exit times, reasons and fills. RMS resolves ATM at start and monitors ticks. Prism chooses the strike at bar close and models next-open fills and intrabar extremes. A matching signal cannot establish fill parity. Keep promotion on hold pending independent validation.

## Export and upload

Use `--sandbox-session YYYY-MM-DD` for one IST date or
`--sandbox-recurring` for scheduled sandbox sessions. The default Analyzer
export records decisions. Prism exports locally with no OpenAlgo connection.
Keep `release.json` for verification and upload only the Python file manually.

For Momentum, create `Prism_momentum_CE` and `Prism_momentum_PE` in OpenAlgo.
Use one weekly ATM NIFTY buy leg per side, MIS market, one lot, 20% stop,
40% target, INR 2400 overall stop, 15:05 exit, and no internal entry schedule
or independent daily loss setting. Set `live_enabled` to false. The exported
runner checks this configuration and applies the combined daily risk limits.

The uploaded runner discovers the two exact names using the OpenAlgo API on
container loopback. The first validated binding is recorded in `pair_bindings`
in `~/.prism/pairs.sqlite3`. A renamed leg, duplicate name, or a replacement ID
stops startup. To replace a pair, pause the schedule, confirm both old and new
pairs are stopped and flat, and reconcile any pending records. Back up the
databases, then remove only the confirmed pair's row by `ce_name` in
`pair_bindings` before validating the new pair on the next run.

Use the OpenAlgo run details, fills, positions, and runner logs to verify
execution. Before upgrading an existing deployment, stop the old schedule,
verify that its pair is flat and any pending dispatch is reconciled, and then
upload the new release. Older exported scripts retain the permissions and
runtime bundled at export time.

### Recover a confirmed dispatch

1. Disable the affected schedule and stop its runner. Back up the OpenAlgo
   databases and both Prism SQLite databases while the runner is stopped.
2. Inspect the `dispatches` table in `pairs.sqlite3` for the CE/PE pair. Match
   its `sid`, `day` and `candle` to exactly one OpenAlgo sandbox run, then
   inspect the run, matched entry and exit fills, and events in OpenAlgo.
   Confirm the pair is stopped and the position is flat.
3. With the schedule still paused, have the operator reconcile only the exact
   rows. Set the verified `run_id` on `dispatches` keyed by `(ce, pe, candle)`.
   For YAML, set it on `yaml_starts` keyed by `(day, ce)` after matching the
   candle. For plugins, match `checkpoint` by the recorded upload ID and day,
   confirm its `ts` is `candle - 60`, then set its `run_id` and clear `pending`.
   Preserve the recorded candle, state, observations and replay digest.
4. Record the evidence and what was repaired. Run the pair readiness checks
   before enabling the next scheduled session. If the remote evidence is
   missing, conflicting, or was restored from a different backup point, keep
   the schedule paused. There is no automatic override for an uncertain start.

A pending checkpoint blocks overlapping RMS legs. Older checkpoint rows can
lack RMS leg IDs. When ownership is unknown, the runner pauses sandbox starts
until the checkpoint is reconciled.
