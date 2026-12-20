---
title: PRISM v1.5 Option 2 hybrid execution - Plan
date: 2026-12-19
type: feat
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: legacy-requirements
execution: code
---

# PRISM v1.5 Option 2 hybrid execution - Plan

## Resume here

**Offline checkpoint, 20 December 2026** — [f98cdac](https://github.com/shiv159/prism/commit/f98cdac) passed [GitHub Actions](https://github.com/shiv159/prism/actions/runs/50575626152) on Windows and both Linux architectures. The current tree adds decision exports, mode rechecks and resumable optimizer results. See [measured results](../evidence/offline-operations.md). **Gate 1 remains on HOLD.** Continue with mock data and unmodified OpenAlgo. No credentials are needed for offline work.

### Completed in mock mode

| Milestone | Working now | Where to resume |
|---|---|---|
| M1 | Locked Python 3.12 environment, offline contract probes and cross-platform CI. | [Evidence and unverified assumptions](../evidence/gate-1.md) |
| M2 | Versioned strategy profiles, configurable entry filters, spot ORB, dynamic CE/PE selection and futures EMA. | [Strategies](http://127.0.0.1:8731/strategies) · [rules](../../src/prism/strategies.py) |
| M3 | CSV and Parquet catalog, multi-day options replay and mock Dhan SDK intraday and rolling-option imports. Reported strikes are aligned by minute. | [Data](http://127.0.0.1:8731/data) · [adapter](../../src/prism/dhan.py) |
| M4 | Shared and fixed portfolio comparisons, exports, 2021–2025 synthetic futures and options studies for NIFTY and BANKNIFTY, annual walk-forward selection, parameter sensitivity, bootstrap and execution stress. Repeat entries are blocked and one-lot exposure is audited in futures stress runs. | [Portfolio](http://127.0.0.1:8731/portfolio) · [Walk-forward](http://127.0.0.1:8731/walk) · [Stress](http://127.0.0.1:8731/stress) |
| M5 | Replay terminal, paper order history, lost-acknowledgement recovery, loopback HTTP checks, SDK WebSocket subscriptions, reconnect and stale-feed tests. Received quotes drive up to four pinned NIFTY and BANKNIFTY options or futures strategies in a shared paper account. Export the decision log to inspect each order. | [Terminal](http://127.0.0.1:8731/terminal) · [feed](../../src/prism/wire.py) · [execution](../../src/prism/streamtrade.py) · [paper fixture](../../src/prism/paper.py) |
| M6 | Local monitoring, scheduled checks, verified backup, mock upgrade and rollback rehearsals. | [Operations](http://127.0.0.1:8731/ops) · [Installation guide](../../deploy/README.md) |

### Streaming checkpoint

- [x] Connect enabled ATM and OTM legs to the same complete quote batches with OpenAlgo shared capital, entry and loss gates. Pin strategy revisions and preserve per-owner quantities, including shared contracts.
- [x] Save input history and paper state on completed minutes. Restore paused after validating the ledger and reconciling mock orders. Ambiguous orders remain on hold. Legacy sessions cannot resume. See [recovery tests](../../tests/mock/test_stream_recovery.py).

### Offline results and remaining performance work

- [x] Import 2021–2025 synthetic Dhan data for both indices. Verify expiry transitions, incomplete strikes, interruption recovery and contention. Materialize the four research relations in DuckDB. Walk-forward studies use the same validated batches.
- [x] Validate 50 shortened replays and a 3,750-bar warm-up on the fixture. Rehearse shared exposure and restart across options and futures.
- [x] Rehearse alerts, holiday checks, backups, temporary restore, failed canary and rollback. Compare ten shadow sessions and five paper sessions in isolation.
- [x] [Parallel OpenAlgo runs](https://github.com/shiv159/prism/commit/9e37a82) passed [160 tests on each CI platform](https://github.com/shiv159/prism/actions/runs/50606842231). The full Windows NIFTY sweep completed all 200 settings across 266 windows with an estimated 1.37 GB process memory footprint. [Operations](http://127.0.0.1:8731/ops) exports all rows.
- [x] **M4 mock performance.** The optional pinned OpenAlgo native benchmark met all three targets twice. Latest single replay 4.090 s, full sweep 25.485 s, estimated memory 0.87 GB. All 200 net totals and trade counts matched the public SDK. See [measurement scope and reproduction](../evidence/offline-operations.md#benchmark-reproduction). The public SDK path remains available as a reference and still exceeds the time limits.

### External validation still required

- [ ] M1 U6 and reference checks require explicit historical access approval, a fresh local Dhan token, verified response conventions and independent exchange evidence. Keep secrets outside chat, Git and OneDrive.
- [ ] M1 U12 and M5 require a separately authorized, isolated OpenAlgo server with no live route. Record its revision and run A1–A5, including expiry and quantity parity, protected exits, restart reconciliation and emergency cutoffs. Local mock HTTP checks cannot qualify RMS.
- [ ] M6 still needs an approved OCI environment, operational drills, the sandbox and shadow sessions below, and operator sign-off. No live trading is authorized.

### Restart and verify

From the repository root run `git status -sb`, `uv sync --frozen --python 3.12`, then `./start.ps1` in PowerShell. Use the [README](../../README.md) for Linux and storage details.

1. On Data, import 9–11 March 2026. Expect 1,125 minutes. Open the selected dataset in the options backtester.
2. On Terminal, disconnect any quotes-only feed, add OTM to the default ATM leg and choose **Stream & trade**. Check the two 65-unit calls at 09:35 IST. Select **Save & suspend**, restart the app, **Restore paused**, verify both order IDs and **Flatten stream**, verify zero open positions and disconnect. The separate replay halt button does not close the stream.
3. Run `uv run --frozen pytest -q tests/mock/test_stream.py tests/mock/test_stream_recovery.py tests/mock/test_wire.py tests/mock/test_terminal.py` and then `uv run --frozen pytest -q`. Update this checkpoint after the next milestone.

## Goal Capsule

**Decision: Option 2.** PRISM owns historical data preparation and Spot-driven strategy decisions. Unmodified OpenAlgo Strategy RMS is the proposed sole owner of sandbox and live orders. The trader must be able to trace each simulated and sandbox trade to the same decision bar, contract and exit rule.

Milestone 1 is the first external qualification gate. Offline prototypes may proceed while it remains on HOLD. This plan supersedes the original phased plan's custom order-management work in M5. Retain the v1.5 F&O behavior, OCI restrictions and [review findings](../reviews/prism-v1.5.md) as acceptance criteria. The implementer documents evidence. The operator controls credentials, sandbox access, freeze and promotion. No live orders or infrastructure changes are authorized.

---

## Product Contract

PRISM will let a trader evaluate Spot-driven NIFTY and BANKNIFTY strategies and reuse the same decisions in simulation and controlled execution. First prove the data and SDK assumptions that would otherwise invalidate years of results.

- R1. As the developer I need repeatable offline checks. Given a clean checkout with locked dependencies, when I run the fixture probe without credentials, then I get a deterministic report with all external observations marked unverified.
- R2. As the trader I need auditable calculations. Given dated independent expectations, when an SDK result differs, then the report identifies the affected era and blocks freeze until a reviewed correction passes.
- R3. As the operator I need bounded data access. Given explicit opt-in and local credentials, when I run the historical probe, then it uses only the two approved chart routes, issues at most ten requests and emits no secrets. Missing credentials cause zero calls.
- R4. As the reviewer I need a defensible decision. Given a missing observation, malformed response or ambiguous policy, when I inspect the Markdown summary, then I see the affected requirement, evidence gap and next action. A successful fixture run alone can never grant readiness.

- R5. Given the same closed Spot and INDIA_VIX bars, when two strategies replay shared data, then each produces reproducible decisions with isolated state and consistent shared capital limits. Shadow decisions never reach RMS.
- R6. Given a changed quote between decision and receipt, when RMS processes an entry, then the resolved expiry, strike, CE/PE and quantity must still match the decision. A route that can silently substitute a contract fails qualification.
- R7. Given an interrupted entry or exit, when the runner resumes, then it must recover authoritative RMS state or freeze and alert. A successful HTTP response alone never proves a fill or flat position.

**Core flow.** Configure private storage → replay offline fixtures → inspect the historical manifest → collect approved data evidence → compare both RMS modes in isolation → publish the route decision and any holds. Report each verdict in plain text and JSON.

**Scope.** M1 covers R1–R7 with bounded probes. Full history, production integration, streaming and OCI remain later work. Keep v1 exclusions including option selling, multi-leg, overnight positions, tick simulation, partial exits and OpenAlgo modifications. Do not introduce a second order manager.

---

## Planning Contract

- KTD1. Use the current Git checkout for code and docs. Keep the environment, data and outputs outside synchronization. Offline M2–M6 work may proceed provisionally while Gate 1 stays on HOLD. Supply secrets only via the process environment or an operator-only file outside Git and OneDrive. Use Python 3.12 only, uv and a frozen lock. Pin openalgo==2.4.1, require dhanhq>=2.3.0 and duckdb>=2.0.1, include pandas, NumPy, PyYAML and development pytest. Verify Windows x64 and Linux ARM64 resolution separately. Package metadata alone cannot prove runtime compatibility.
- KTD2. Keep probes in scripts and tests. Separate offline replay, Dhan historical reads and RMS sandbox probes by command and credentials. CI uses fixtures only. For sandbox tests use a separately authorized isolated instance with no live broker route. Verify the actual server mode before each action and abort on unknown, changed or live mode. Do not switch modes automatically.

- KTD3. Each evidence row contains case ID, environment, SDK version, source and effective date, sanitized parameters, expected result, observation, verdict and remediation. Store private JSON and Markdown under the data directory, commit only sanitized evidence summaries. Never record tokens, account IDs, headers or raw responses. Distinguish fixture, SDK, independent reference and observed provider evidence.
- KTD4. Later data flows from Dhan to DuckDB index_1m (underlying, timestamp), opt_rolling_1m (underlying, expiry flag/code, relative strike, side, timestamp), opt_strike_1m (underlying, expiry date, strike, side, timestamp, provenance) and download_log (endpoint, parameter hash). Read-only arrays feed a single Spot/VIX decision function shared by research, shadow and the runtime adapter.
- KTD5. Prefer native SDK indicators, reference data, costs, metrics, optimization, walk-forward and tearsheets wherever fixture outputs match. Try native portfolio backtesting first. Permit a narrow replay loop for demonstrated gaps such as changing option contracts. Document any unsupported native feature and its replacement test. Never run bt.live alongside RMS for the same strategy.
- KTD6. PRISM records a decision ID, strategy, mode, bar close time in IST, Spot close, side, expiry, strike, quantity, action and reason. The adapter maps decisions to approved RMS actions and records correlation references for audit. RMS owns broker submission, protective orders, cancellation, reconciliation, account protection and recovery. PRISM checks reported outcomes and blocks new signals on ambiguous state. It never issues a compensating broker order or blindly retries a timed-out request.

### Option 2 compatibility decision

Use the [SDK 2.4.1 release](https://pypi.org/project/openalgo/2.4.1/) and [RMS mode documentation](https://github.com/marketcalls/openalgo/blob/main/docs/prompt/strategy_rms_documentation.md) as starting points. Pin the tested server revision separately and record its configuration fingerprint. Requalify affected cases after upgrades.

| Candidate | Mapping to test | Reason to reject |
|---|---|---|
| Signal | Match a configured exact contract and send long_entry / long_exit for purchased calls and puts. Verify a later signal can select a different strike safely. | Required contracts cannot be selected through supported configuration, or the wrong leg can be acted on. |
| Batch | Test separate single-leg CE and PE configurations with start / stop. Compare relative strike resolution with the frozen decision under price drift. | Receipt-time pricing changes the contract, or the required Spot exit cannot target the correct run. |

Prefer signal mode if both pass. Qualify one route per instrument class end to end. Never mix entry and exit modes for a position. Rejecting an unused candidate is acceptable. If neither qualifies, report HOLD with the smallest failing example and request an architecture decision. Do not silently switch to futures only, custom execution or relaxed stops.

### RMS acceptance cases

- A1. Replay two strategies over the same bars with competing margin requests. Verify strategy isolation, aggregate limits, deterministic ordering and zero shadow submissions. Record whether native replay meets these requirements.
- A2. Use ATM 22,000 and step 50. Offset +1 means CE 22,050 and PE 21,950. Test negative offsets, half steps, expiry rollover and a second entry after Spot crosses a strike boundary. Verify against the independent contract master. Require pre-submission protection against a changed selection.
- A3. Move Spot through the exit threshold while the option premium stays unchanged. Verify the intended exit, broker-side protective stop, cancellation confirmation and residual quantity after partial fills. Test a late stop acknowledgement and require no reverse position. Record initiation and confirmed-flat times separately against review item 6.
- A4. Interrupt acknowledgement, replay a duplicate signal and restart mid-position with two same-symbol strategies. Verify attribution, no duplicate exposure, no orphan stops and a freeze on missing proof. Include rejected and queued actions, a no-op response and an unavailable status service.
- A5. Exercise the daily loss limit, kill switch, scheduled square-off and a non-flat close. Confirm orders and positions independently from sandbox records. A simulated fill cannot establish live broker behavior. Record outstanding live-only checks as promotion blockers.

### Gate 1 evidence matrix

For resolver evidence, import a sanitized, dated OpenAlgo optionsymbol capture with server version, input parameters and observed symbols. Compare with the matching independent Dhan contract master. If absent, report HOLD and request a separate read-only sandbox capture. The historical probe must never contact OpenAlgo.

| Case | Required evidence | Hold when |
|---|---|---|
| SDK | Import and inspect ta, causality, reference, costs, calendar, resample, metrics and report. Exercise analyse with opening wealth, Monte Carlo with simulations, correlation and Layout on known trades. | Schema, units or output differ |
| Reference | Compare independent dated exchange fixtures for 2021–26 lot changes (source hypotheses NIFTY 50→25→75→65, BANKNIFTY 25→15→30→35→30), expiry transitions, October 2024 costs, December 2026 session boundaries and special sessions. Compare flat 20 brokerage and rounded contract notes. | Any era lacks authoritative evidence |
| Strike | Check CE and PE at −1, 0, +1, both half-step directions and next expiry against independently known contracts. Record the sign conflict in review item 2. | Convention and resolver disagree or resolver remains unverified |
| Intraday | Calls 1–2 use adjacent historical windows spanning a known session boundary. Verify IST timestamps, inclusion and field lengths against known records. | Empty or ambiguous boundary |
| Rolling | Calls 3–4 sample 2022 NIFTY weekly CE/PE. Calls 5–6 compare BANKNIFTY weekly before and monthly after the November 2024 transition. Calls 7–8 compare codes 1 and 2 on a known expiry day. Calls 9–10 probe near and distant strike bands at absolute offsets 10 and 3 in 2026. | Actual series, units, boundaries or supported range remain unclear |
| Access | Record environment and entitlement. Independently verify static IP policy and band limits with provider evidence. | One successful request is the only policy evidence |

Choose actual listed dates from the dated fixtures before sending. Compare timestamps, strike, expiry identity, OHLC, IV, OI and Spot where applicable. A sample at a limit cannot prove the first unsupported value. Use a single local run ledger per authorized batch across hosts, with only one designated host permitted to send. Keep untested directions, eras or policy unresolved until documented or separately authorized. Never infer a proxy requirement from an authentication error.

---

## Implementation Units

Each row is a standalone task prompt within the constraints above. Estimates assume one developer with data access and exclude external waits. Budget 19 hours for U1–U7 and 22 additional hours for U8–U14, about 41 hours total. Sandbox availability and remediation may extend the schedule.

| ID | Depends on | Estimate | Task prompt and acceptance check |
|---|---|---|---|
| U1 | — | 2 h | In the verified KTD1 implementation checkout bootstrap pyproject.toml, uv.lock, .python-version, .gitignore and .env.example in place. Exclude secrets and private outputs. Verify frozen sync and reject Python 3.13. |
| U2 | U1 | 3 h | Build scripts/probe_contracts.py and tests/probes/test_report.py. Send a synthetic passing and missing case through the CLI to both reports. Assert stable ordering, redaction and a HOLD verdict offline. |
| U3 | U1 | 3 h | Create config/reference/{underlyings,special_sessions}.csv and config/strategies.yaml with capital, brokerage, buffer floors, futures points and modes. Add tests/probes/test_config.py. Reject missing capital and unknown modes. Use mode_expected sandbox and shadow examples only. |
| U4 | U2, U3 | 4 h | Add scripts/probe_sdk.py and tests/probes/test_sdk.py for SDK, reference and strike rows. Compare dated independent fixtures. Deliberately perturb a lot size and verify the exact failing era. Only add reviewed overrides for demonstrated failures. |
| U5 | U2, U3 | 3 h | Add scripts/probe_dhan.py and tests/probes/test_dhan.py. Use fake transport first. Allow only historical chart paths on the fixed Dhan host, disable redirects and retries, cap at four calls per second, and reject request eleven. Test missing credentials, 401, 429, malformed arrays and timeouts. |
| U6 | U4, U5 | 2 h | In scripts/probe_contracts.py expose a dry manifest and explicit historical mode. Run the approved matrix once off market with a private local token. Count attempted sends before dispatch, stop on access or transport failure and mark remaining cases unknown. Verify logs contain no credential canary. |
| U7 | U6 | 2 h | Write the data and SDK section of docs/evidence/gate-1.md from reviewed sanitized results. Link each requirement to evidence, identify remaining holds and record platform results. Demonstrate that one unknown prevents freeze and no decision automatically enables orders. |

### OpenAlgo assessment

| ID | Depends on | Estimate | Task prompt and acceptance check |
|---|---|---|---|
| U8 | U4 | 2 h | In scripts/probe_openalgo.py record SDK and server identities, available actions, status queries and isolation checks. Prove that unknown or live mode sends nothing. |
| U9 | U8 | 3 h | Add tests/probes/test_portfolio.py for A1. Compare native portfolio output with independently calculated decisions, cash and margin. Document any replay gap. |
| U10 | U8 | 4 h | Build A2 fixtures in tests/probes/test_contract_selection.py. Compare both mode mappings and reject wrong strikes, stale contracts and unsupported legs before dispatch. |
| U11 | U10 | 3 h | Add tests/probes/test_spot_exit.py for A3. Check immutable entry identity, Spot-driven exit and a late protective fill against fake RMS. |
| U12 | U9–U11 | 4 h | In scripts/probe_openalgo.py exercise viable routes on isolated sandbox only. Capture A1–A3 and A5 results by decision ID. Mark unobservable behavior unknown. |
| U13 | U12 | 4 h | In tests/probes/test_recovery.py inject A4 failures and compare with authorized sandbox restart evidence. Verify one attributable outcome or explicit freeze. |
| U14 | U7, U13 | 2 h | Complete docs/evidence/gate-1.md with R1–R7, A1–A5, selected routes, rejected alternatives and native versus custom ownership. Publish HOLD even when blocked units cannot run. |

### Subsequent milestones

These are the original acceptance criteria. The checkpoint above tracks provisional implementation separately from formal acceptance.

1. **M2, shared decision logic.** Build bars, strategy hooks, ORB, filters and deterministic contract selection under src/prism. Wrap qualified SDK functions. Validate 50 truncations, 3,750-bar warm-up and isolated state. Emit the KTD6 decision record for each action.
2. **M3, historical data.** Add locked resumable Dhan downloads and causal reconstruction in src/prism/data. Resolve review item 3. Replay raw prefixes and verify identical fills, cross-platform contention and a three-month multi-regime sample. Do not silently fill unavailable contracts.
3. **M4, research MVP.** Use the U9–U10 replay decision to run ORB, then shared portfolios and sweeps. Verify next-open execution, stop precedence, slippage, costs and margin. Export trades, equity, summary and tearsheets. Measure five years in ≤5 seconds, 200 combinations in ≤45 seconds and ≤4 GB RSS on a documented Windows host. Benchmark independently of strategy profitability.
4. **M5, thin RMS adapter.** Implement feed normalization, decision mapping, mode checks, status, alerts and shadow replay under src/prism/live. Route approved actions through the qualified RMS interface only. Exclude custom broker.py, order journal and reconciliation engine. Repeat A1–A5 on the integrated path, including the 15:45:30 IST guard and review items 5, 6 and 8. Confirm identical decisions on identical inputs and no shadow traffic.

5. **M6, operations.** After deployment isolation, test timers, login reminders, backup restore, rollback and holiday recovery on OCI ARM64. Prove five clean full sandbox sessions. Require ten clean shadow sessions per additional strategy, full parity and zero unresolved freezes. Live requires separate operator authorization and emergency coverage.

**Strategy eligibility.** Require ≥100 trades, ≥30 out-of-sample trades per fold, net profit factor ≥1.30 after costs, drawdown ≤15% and ≥95% real-price coverage for options under the agreed definition. Futures above one lot also require ≥40 captured days, median difference ≤10% and total difference ≤15% against proxy. Missing evidence blocks promotion.

---

## Verification Contract

Planned commands from the checkout after implementation, in order.

1. Run `uv sync --frozen --python 3.12` on both targets and `uv run --frozen pytest tests/probes` without credentials. Require all offline checks to pass.
2. Run `uv run --frozen python scripts/probe_contracts.py --offline` twice and compare normalized results. Then review `--manifest` with the same command prefix. Neither mode may send traffic.
3. Only after opt-in, use `--historical --max-calls 10` on the authorized host outside 08:55–16:00 IST weekdays. A failed run consumes its attempted calls. Preserve the budget across restart in a locked private run ledger. Do not repeat the batch automatically.
4. Run `uv run --frozen python scripts/probe_openalgo.py --offline` against both candidate fixtures. Verify refusal on missing, mismatched and live mode. No broker or server credentials are required.
5. Only with separate sandbox authorization and KTD2 isolation, run `uv run --frozen python scripts/probe_openalgo.py --sandbox`. Compare A1–A5 with authoritative sandbox records. If unavailable, leave sandbox cases unknown and issue HOLD. This command must never use the Dhan historical token.
6. Inspect R1–R7 results. Test missing references, wrong expiry, duplicate timestamps, stale evidence, a secret-bearing exception and an unsupported RMS action. All must block the affected route or produce a sanitized hold.

---

## Definition of Done

U14 must distinguish completed, failed and unrun checks. A HOLD report documents the blocker and next evidence needed. Gate 1 passes only when both platform checks and required data contracts pass, the strike convention is reconciled, the research path is justified, and a complete RMS route per required instrument class passes A1–A5 in sandbox. The operator records the freeze before accepting the provisional milestones or integrating a broker. Any unresolved safety requirement blocks the affected route. No gate automatically enables live trading.
