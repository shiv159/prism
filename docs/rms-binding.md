# Hosted RMS fixture contract

Gate 1 remains on HOLD. This is a normalized offline fixture interface. No installed server, pagination behavior, isolation, fill quality, independent exit capability or transport has been verified. The executable example is in [test_hosted_rms.py](../tests/option2/test_hosted_rms.py).

## Inspecting saved Strategy API responses

Source review of the installed prism-paper tree covered `restx_api/strategy.py`, `restx_api/strategy_schema.py`, `database/strategy_module_db.py` and the installed SDK's `openalgo/strategy_api.py`. This was an offline review. It establishes the response layout only.

Use sanitized, already recorded response bodies as in [test_rms_snapshot.py](../tests/option2/test_rms_snapshot.py). Keep each status envelope intact, including its sibling `run`. Pass all-run orders and unfiltered events for each side. Supply the actual request limits if they differ from the defaults.

```python
from prism.hosted.rms_snapshot import map_rms_capture

capture = map_rms_capture(
    {"CE": ce_responses, "PE": pe_responses},
    {"CE": 1, "PE": 2},
    run_limit=100, event_limit=500,
)
```

Each side maps `status`, `runs`, `orders` and `events` to success envelopes. The mapper reads no settings, creates no clients and drops event payloads and messages. Malformed identities or failed responses raise ValueError. Save the returned dictionary as JSON for the parity execution command. It reports `capture_gaps` and fails E. A capture always has `complete=False` and `eligible=False`.

| Source observation | Consequence |
| --- | --- |
| Status includes configuration and the current run. Mode belongs to a run. | Idle status cannot establish sandbox mode, account isolation or exclusive ownership. Weekly expiry and ATM offsets cannot establish dated contract terms. |
| Runs cap at 500 and events at 1,000, newest first with no cursor. The store can return empty lists on query exceptions, including for orders. | Hitting a limit flags possible truncation. Short or empty lists cannot prove completeness. Separate reads have no shared snapshot boundary. |
| Batch start accepts strategy ID and mode. Success supplies run ID, mode and legs. The engine records API starts as manual. | No decision ID round trip or reliable attribution after timeout. Never match by nearest time or retry automatically. |
| Orders include a local ID, broker reference, symbol, quantity, nullable filled quantity and average price. Runs include realized P&L. | Preserve aggregates separately. Individual Analyzer fills, positions, fees and event resolution still need independent evidence. A stop timestamp does not confirm closure. |

## Ownership and authority

All script versions must share one private, durable host-local SQLite file outside Git. Pass its path to `HostedGuard(path, clock, authority)`. The clock returns Unix seconds. The callback `authority(decision, binding)` must return exactly True for the approved release, policy and account and must verify exclusive ownership, including disabled legacy starts. The guard alone cannot exclude other hosts or an old process that ignores its lock. Never delete the file to clear an unknown intent.

The binding contains an opaque account_alias, distinct positive integer rms_ids keyed by CE and PE, config, and rms_config_digest computed by `config_digest(config)`. Copy the exact BASELINE from hosted/rms.py and supply the verified ISO expiry, quantity, lot_size, tick_size and explicit nonnegative slippage_reserve in rupees. Freeze the digest in the external approval. Use the same dated terms for both IDs. The callback must also approve any nondefault resolution_policy or requirement for exact pre-entry routing.

## Adapter reads

`reconcile_pair(client, binding, session_date, guard=guard)` takes an ISO IST date. Call before warm-up, during monitoring and after interruptions, including expired authority or silent feeds. Monitoring must continue independently of the signal loop during any exposure. Without a guard the result is a snapshot only and lacks durable intent, clock and cutoff checks.

`client.snapshot(account_alias, rms_ids, session_date)` must return a single consistent and exhaustive view across all pages, both IDs and historical intents. Mark complete true only after verifying account isolation, run ownership, all page boundaries and absence of missing records. Return account_alias, session_date, as_of in Unix seconds, sandbox mode, hosted owner, status keyed by integer strategy ID with side, mode, config and active_run_id, and all five collections below. Each row identifies rms_strategy_id and rms_run_id. Every row except events carries the resolved contract.

- Runs carry decision_id, expected_contract, session_date, mode, owner and status (active, pending, closed or rejected). Terminal runs need gross_pnl and nonnegative costs in rupees.
- Orders carry order_id, quantity, filled_quantity and status (pending, partial, filled, cancelled or rejected).
- Fills carry order_id, quantity and BUY or SELL action.
- Positions carry signed quantity per contract and run. Never net different strikes together.
- Events carry a resolved boolean. Unresolved risks block eligibility.

Report alerts to an operator. Flatness requires no active run, pending order, unmatched fill quantity or nonzero position. A closed run alone cannot confirm closure. Snapshot errors and unresolved ownership require investigation. After 15:10 IST any unconfirmed exposure needs escalation. RMS retains exit management. The guard never stops or replaces a run.

## Start request

`request_start(decision, binding, client, guard)` expects decision_id, minute close ts, feed_ts in Unix seconds and a contract with underlying, exchange, product, ISO expiry, opt_type, strike, quantity, lot_size and tick_size. Both sides share two starts and ₹5,000 daily. Deduct losing gross outcomes and actual costs without crediting profits. Require ₹2,400 plus ₹100 and the explicit slippage reserve for the next start. These are trigger budgets and cannot guarantee fill limits.

The guard persists a unique account, unordered pair, IST date and minute before calling `client.batch_start(strategy_id=..., mode="sandbox", decision_id=...)`. Return mode, decision_id, rms_strategy_id and rms_run_id. Unknown responses, timeouts and missing runs require reconciliation against the same decision and expected contract. No automatic retry or manual replay is safe. A started result acknowledges the run only. The post-start snapshot supplies actual_contract and exact_match.

Default exact_match qualification compares resolution after acceptance. Setting require_exact_pre_entry true blocks requests because this interface cannot guarantee a strike. Keep dynamic_atm_experiment evidence separate and replay it with observed resolution-time prices before analysis. It cannot replace fixed-strike evidence. Neither fixture checks nor local simulation authorize field use.
