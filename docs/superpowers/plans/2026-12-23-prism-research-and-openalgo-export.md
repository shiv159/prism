# Prism research and OpenAlgo strategy export implementation plan

> Superseded: this historical plan describes retired Prism runners, RMS tracking and earlier export modes. The current supported workflow is in [README](../../../README.md) and [OpenAlgo hosting](../../openalgo-hosting.md).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal** — Research and backtest in Prism, upload one reproducible Python file to OpenAlgo, and verify hosted decisions and Analyzer outcomes without a second Prism process.

**Architecture** — Prism owns historical evidence, simulation, comparison, packaging and offline replay. OpenAlgo Python Strategies hosts the frozen signal code and a small feed adapter. OpenAlgo Strategy RMS and Analyzer own orders, positions, exits and execution records.

**Tech stack** — Python 3.12, repository lockfile, OpenAlgo SDK 2.4.1, pandas, NumPy, PyYAML, DuckDB, HTTPX, pytest. Prefer existing dependencies and the standard library.

**Spec** — [Target operating model](#target-operating-model) below, [existing research requirements](2026-12-21-option-b-lite.md) and [December 23 safeguards and Q01–Q11](2026-12-23-prism-openalgo.md#gate-4a--offline-tests). Proposed migration, not a release approval. Once adopted this replaces the earlier plan's end state of running a Prism session alongside OpenAlgo. Keep its qualification gates.

## Global constraints

- Gate 1 remains **HOLD**. No live path, live enablement, direct broker fallback, automatic upload, automatic start or automatic promotion. Development and CI use offline fixtures. Field observation and Analyzer sessions are separate, explicitly authorized operations.
- Preserve the existing `--execution-owner prism` default, tracking and recovery for Prism-started sessions until cutover. Never start `prism.live.runner` for an OpenAlgo-owned export. Do not run both owners on the same account and strategy pair.
- Start with `orb_nifty_1m`, then independently qualify `ema_nifty_1m`. NIFTY on NSE_INDEX supplies signals. NFO MIS, one BUY leg, one dated lot, nearest verified expiry including monthly replacement weeks. One open or pending position across dedicated CE and PE IDs.
- Preserve the [current configuration](../../../config/strategies.yaml) as a checked baseline. Maximum two combined starts per IST session, ₹5,000 daily budget, ₹100 fee reserve and explicit slippage reserve. Stop new entries at 15:00, RMS exit at 15:05, confirm closure by 15:10. Premium stop 20%, target 40%, overall loss trigger ₹2,400 per run. No automatic re-entry, trailing or spot exits. These are triggers, not guaranteed fill limits. Validate the tested exit model before export.
- Do not change OpenAlgo, broker settings or historical archives. Redact secrets and account identifiers. Store immutable research reports and private host evidence outside Git. No credentials in source, manifests, examples or logs.

## Review focus

| Failure | Required behavior | Test task |
|---|---|---|
| Startup halfway through a minute or reconnect across a close | Never make a decision from a partial, stale or duplicate bar | 3 |
| A corrected candle appears after the decision | Preserve both revisions and replay only the one then available | 2, 4 |
| An offline artifact is uploaded, renamed or edited | No network on offline execution, no authority from a filename or embedded flag | 5, 6 |
| A price moves through an ATM boundary between decision and RMS resolution | Record both contracts, fail exact-match qualification, preserve management of any exposure | 7, 8 |
| The host restarts after sending a request but before receiving its run ID | Reconcile both IDs, block duplicates and refuse to act on a replacement run | 7 |

## Target operating model

```text
Dhan spot + rolling options → verified fixed contracts → Prism portfolio replay
                                                         ↓
                                         selected run + frozen rule + input contract
                                                         ↓
                                     local release record + ONE uploadable .py
                                                         ↓
OpenAlgo history + observations → hosted closed bars → same rule → entry checks
                                           ↓                         ↓
                                  decision evidence           sandbox RMS pair
                                           ↓                         ↓
Prism offline parity report ← sanitized evidence + OpenAlgo run/order/fill exports
```

**Success for the user** — With Prism closed, the hosted script can warm up, evaluate the tested rule and, only when qualified and authorized, request a sandbox RMS start. OpenAlgo manages the resulting position even if the script stops. Prism later reads evidence without controlling the run. Verify that operational behavior on the target host before cutover.

| Responsibility | Owner and boundary |
|---|---|
| Research | Prism keeps Dhan downloads, dated contract evidence, portfolio accounting, costs, holdout/stress analysis and comparison. Keep the historical fill model explicit. |
| Distribution | Prism freezes one rule and emits one upload file. The local release record, input data, tests and reports stay in Prism. No repository installation, adjacent YAML, launcher directory or running Prism service on the host. |
| Hosted decisions | The script uses the SDK and frozen rules. It records closed inputs, decisions, suppression reasons and the minimum durable information needed to avoid duplicate starts. |
| Execution | RMS manages each accepted run. Analyzer supplies simulated orders, fills, positions and P&L. Use dedicated sandbox batch IDs. Never combine direct orders, webhook entries and RMS starts for one decision. |
| Audit | Join research run ID, strategy fingerprint, release digest, host script ID, IST date, decision ID, RMS strategy ID and RMS run ID. Store only references and evidence snapshots in Prism. Never infer a fill from an acknowledgement. |

**Why this route** — [Python hosting](https://docs.openalgo.in/new-features/python-strategy-hosting) accepts a script and manages its process. [RMS batch starts](https://docs.openalgo.in/trading-platform/python/strategy-management) require explicit mode. The [SDK live engine](https://docs.openalgo.in/trading-platform/python/live-trading) limits a strategy to one symbol, which does not cover the current spot-to-dynamic-option workflow. Evaluate native recording as an optional evidence source. Do not rewrite the portfolio engine around it.

### Baseline and migration dependencies

- [app.py](../../../src/prism/app.py) still exposes `run` and an audit-only `paper`. Both prepared and database backtests write `offline_only=True`. [export.py](../../../src/prism/export.py) currently produces directories. Its OpenAlgo launcher verifies only. Preserve these contracts while introducing a new format.
- [runner.py](../../../src/prism/live/runner.py) currently subscribes to NIFTY LTP before fetching seven calendar days of history. [bar_builder.py](../../../src/prism/live/bar_builder.py) closes on rollover. [state.py](../../../src/prism/live/state.py) protects Prism-owned intents. Reuse tested behavior where applicable.
- The December 23 EMA qualification recorded `feed_silence`, `halted=true`, `passed=false`. There is no paired provider baseline. Offline fixture agreement proves portability for those inputs only.
- Sequence — **1 → 2 → 3 → 4** delivers a read-only parity tool. **1 → 5** delivers stand-alone offline exports. **3 + 4 + 5 → 6** delivers hosted observation. **6 → 7 → 8 → 9 → 10** adds sandbox qualification, then cutover and deletion. A blocked field gate does not block offline research.

## Implementation record — offline first pass

| Task | Delivered in the workspace | Evidence still required |
|---|---|---|
| 1 | Schema 3 database and prepared manifests, comparison and requirements digests, reusable mapping loader | Validate additional field-dependent rules before widening the adapter |
| 2 | Local snapshot comparison for CSV, Parquet and DuckDB including dated rolling-option fixtures | Paired provider snapshots, calendar coverage and revision measurements |
| 3 | Shared bar builder, normalization, injected LTP feed and checksummed event writer | Actual adapter clocks, special sessions, bounded history calls, watchdog independent of iterator progress, SDK recorder evaluation |
| 4 | Raw signal replay, logged-decision comparison and optional second input tape | Matched Dhan, OpenAlgo and hosted recordings. Full contract and fill checks remain unmeasured |
| 5 | Offline ORB/EMA single-file builds, external receipt verification and isolated replay | Actual host upload and deployment approval belong to Task 6 |
| 6 | Separate qualification records, bound approvals, injected observation loop and offline single-file rehearsal | Independent host identity and approval store, provider clock and latency evidence, real process scheduling |
| 7 | Sandbox-only fixture protocol, shared durable intent guard, restart and reconciliation checks | Actual RMS binding, complete server snapshots and independent exit supervision |
| 8 | Offline execution comparison, contract/position and fill reconciliation, JSON and Markdown evidence | Paired provider samples and authorized observation and Analyzer sessions. No field gate has passed |

Ruling: qualification scripts use trusted fake clients only while provider comparisons are outstanding. No request is sent to an OpenAlgo host. See [hosting](../../openalgo-hosting.md), [RMS](../../rms-binding.md) and [evidence review](../../parity-runbook.md).

Ruling: keep directory generation as the shared validation stage inside a temporary directory to preserve all existing release guards. This adds local staging I/O. The published script has no dependency on the staging directory.

Ruling: use injected feed fixtures only. A successful offline replay does not qualify a feed, authorize a session or resolve the recorded silence failure.

### December 24 offline verification

The local evidence root is `C:/trading/prism-data/parity`. Keep the original failed preparation in `offline-2412/prep`. The separate expanded terms file adds March 4 NIFTY March 10 calls at 24050 and 24100 checked against the hash-matched NSE bhavcopy and existing same-day tick and strike terms. The second preparation in `offline-2412/verified` covered 526 candidates over 19 sessions. Both premium runs in `offline-2412/run` remain INCONCLUSIVE. The two single-file releases are offline only.

* A and B — `nifty-five-year-20261224/coverage.json` records batch hashes, gaps and comparisons. The final day required a separate request through December 24. Of 477,744 rows, 14,981 fell outside the reference grid. Of 463,075 expected minutes, 312 were missing and 232 invalid. Keep only the 1,180 complete regular sessions for individual session analysis. Never bridge gaps for warm-up. The original 16,875 Historify rows matched OHLCV and OI. All 7,125 March Prism rows matched OHLCV. This tests overlapping history only.
* C — In `offline-2412`, rerun each standalone file with Python 3.12 in isolated mode and `--events history-dec16.jsonl` or `--events recorded-dec23.jsonl`. Compare the returned array to decisions in the corresponding replay JSON. The first tape uses one prior session and 90 historical minutes. The second uses 2,033 warm-up bars and 15 tick-built minutes before the original halt. Both tapes reconstruct availability at minute close. All 210 decisions agreed, including 11 positive signals. These tapes cannot measure delivery time, resolve the observed EMA timing difference between sources or qualify a halted session.
* D and E — Reviewed historical terms cannot establish actual RMS resolution. See the [capture limitations](../../rms-binding.md), [observation requirements](../../openalgo-hosting.md) and [retirement audit](../../cutover.md). Keep starts blocked pending independent evidence and approval.

Windows verification passed 477 tests and all five offline probe commands. No field session, Linux CI result or independent review is claimed.

## Implementation tasks

Paths below start at `src/prism/` for source and `tests/option2/` for tests unless stated otherwise. Each task is a separate reviewable change. For each named test file, add the stated regression first, run `uv run --frozen pytest tests/option2/FILE -q` and confirm the intended failing assertion or missing interface. Implement the smallest change, rerun that selection and the named regressions, then commit only that task's files after green. Keep prior uncommitted work separate. Run the full offline gate before each milestone.

### 1. Freeze the strategy's data and execution requirements

**Files** — Extend `core/context.py`, `core/registry.py`, `app.py`, `backtest/reporting.py`, `export.py` and `test_strategy_context.py`. Add `test_release_contract.py`.

- [ ] Pin `test_orb_requirements`, `test_ema_restart_prefix`, `test_previous_session_holiday` and `test_requirements_change_digest`. Assert ORB needs 15 opening minutes plus one completed bar, EMA 5/15 needs the current session prefix and at least 16 completed bars, previous-day breakout needs the complete prior trading session and two current bars.
- [ ] Extend existing `DataRequirements` and add `resolve_inputs(defn: StrategyDefinition) -> DataRequirements` in the registry. Use one definition for research, replay and export. Include signal exchange/symbol, required versus optional fields, base and derived intervals, warm-up, session calendar, reset/seed policy, bar label, completion and gap policy. Separate required input fields from fields used for simulated fills.
- [ ] Record execution exchange, expiry policy, signed offset, strike step, rounding, lot/tick terms, exit mode, cost/slippage model and contract-selection policy. Reject unsupported dependencies, including true volume/OI or quotes on an LTP-only adapter. A derived 5m bar requires five consecutive closed minutes anchored to exchange open.
- [ ] Version the run manifest. Persist canonical requirements and a separate SHA-256 requirements digest alongside the existing strategy fingerprint, effective execution, evidence hashes, comparison digest and code fingerprints. Preserve old run readability. Require a fresh run for the new format when evidence is missing. Never guess missing parameters or change historical decisions.
- [ ] Pass `test_strategy_context.py`, `test_release_contract.py`, `test_app_cli.py` and `test_export.py`. Confirm a changed reset policy, expiry basis or exit model invalidates the new release.

### 2. Build a read-only historical comparison

**Files** — Add `parity/__init__.py`, `parity/sources.py`, `parity/compare.py` and `test_parity_sources.py`. Extend `app.py`. Reuse `data/contract_planner.py` and `data/expiry_map.py`.

- [ ] Test `test_epoch_ms_ist_open`, `test_shifted_source_is_not_autofixed`, `test_duplicate_revision`, `test_zero_vs_missing_oi` and `test_held_contract_outside_band`. Require 09:15 IST = 03:45 UTC, reject ambiguous timestamps and preserve unmatched rows.
- [ ] Define `read_snapshot(path: Path) -> pd.DataFrame` for a source manifest referencing sanitized CSV/Parquet or read-only research DuckDB. Require source kind, actual broker if known, adapter/SDK revision, symbol/security ID mapping, time unit, timezone, bar label, retrieval instant, file digest and revision. Unknown provenance stays unknown. Use exported Historify snapshots to avoid host DB locks.
- [ ] Normalize to UTC open seconds, half-open intervals and IST calendar dates. Preserve native values, optional field availability, units, OI snapshots, volume basis and availability times. Do not infer zero activity from missing fields. Validate finite OHLC and price bounds. Retain duplicate/conflict diagnostics before canonicalization.
- [ ] Implement `compare_bars(left: pd.DataFrame, right: pd.DataFrame) -> dict` using a full outer join on exchange, canonical instrument, interval and open time. For options include underlying, actual expiry, strike and CE/PE. Reconstruct rolling rows with verified dated terms. Never join on ATM labels, substitute another expiry or forward-fill an absent option.
- [ ] Expose `parity bars --left LEFT.json --right RIGHT.json --out NEW_DIR`. Produce `summary.json` and `differences.csv` with coverage by source, duplicates, revisions, missing and extra keys, exact OHLC matches, signed and absolute drift, p50/p95/p99/max, increments where defined, volume and OI comparability. Separate unavailable from failed comparisons. Verify no network, writes to inputs or overwrites.

### 3. Share closed-bar construction and capture exactly what was seen

**Files** — Add `core/bars.py`, `hosted/__init__.py`, `hosted/feed.py`, `hosted/evidence.py` and `test_hosted_feed.py`. Adapt `live/bar_builder.py`, `live/oa.py`, `live/runner.py` and `live/feed_transport.py` through compatibility imports. Preserve legacy call sites.

- [ ] Run existing bar, feed and runner fixtures before extracting pure history normalization and tick aggregation. Add `test_overlap_one_close`, `test_midminute_start`, `test_late_tick_frozen_close`, `test_reconnect_gap`, `test_missing_last_tick`, `test_silence_without_callback` and `test_cumulative_volume_reset`.
- [ ] Define `iter_closed_bars(client, requirements: DataRequirements, clock, recorder) -> Iterator[CompletedBar]` in `hosted/feed.py`. Subscribe before history, queue bounded events, request actual required trading sessions, exclude forming candles, deduplicate overlap and warm indicators without retrospective entries. Reject a partial startup minute unless fully recovered with validated closed history. Never synthesize a close on a timer.
- [ ] Preserve adapter timestamp, exchange event time when trustworthy, callback receipt, processing and availability times separately. Test the installed Dhan adapter's wall-clock timestamp versus last-trade time and the history conversion under UTC and IST host timezones. Declare the selected bucketing clock per feed. Reject unsupported semantics. Never count cumulative volume as per-tick volume.
- [ ] Freeze the first accepted decision bar. Record a corrected value as a later observation. Ignore late ticks for already closed bars. On overflow, unresolved conflict, missing required history, stale input or three minutes of silence, halt entries. Use an independent watchdog, even with zero new ticks. Keep existing-position monitoring alive.
- [ ] Implement `EvidenceWriter.append(event: dict) -> None` with ordered, versioned JSONL outside Git, an explicit completion record and file digest. Include warm-up bars, revisions, decisions and no-signal evaluations, accepted timestamps, data quality, rule state inputs and gate outcomes. Redact secrets. Treat truncation or failed audit persistence as unsafe for entries. Compare SDK tick recording against these requirements before removing any custom capture.

### 4. Prove signal and contract parity independently

**Files** — Add `parity/replay.py`, `parity/report.py`, `test_parity_replay.py` and `test_parity_contracts.py`. Extend `app.py`. Use `core/context.py`, `core/strike.py` and the registered evaluators.

- [ ] Test `test_identical_prefix_100_percent`, `test_missing_no_signal_minute`, `test_restart_same_state`, `test_revision_after_close`, `test_ema_cross_flip` and `test_atm_boundary`. A missing event or an empty comparison cannot pass.
- [ ] Implement `replay_events(path: Path, defn: StrategyDefinition) -> list[dict]` using each decision's as-of cutoff, initialization and then-visible input prefix. Recompute signals independently of logged outcomes. Compare every eligible minute including no signal, timestamp, direction, side, rule values, stop, target and expected strike before risk gates.
- [ ] Run three controlled comparisons with one frozen definition. (1) Same hosted tape in both interpreters. (2) Dhan versus OpenAlgo historical bars. (3) OpenAlgo historical versus hosted first-seen bars. Identify the first divergent input and decision, changes in timing, additions and suppressions. Never conflate data drift with nondeterminism.
- [ ] Expose `parity replay --run RUN --strategy ID --events EVENTS.jsonl --out NEW_DIR`. Store denominators, first divergence, per-session rows and separate A–E verdicts. Return 0 for passed requested checks, 1 for failed/incomplete evidence and 2 for invalid invocation. A missing execution dataset stays unmeasured even if signal replay passes.

### 5. Produce a deterministic, single-file offline export

**Files** — Extend `export.py`, `app.py` and `core/registry.py`. Create `single_file.py`, `hosted/entry.py` and `test_single_file_export.py`. Keep `test_export.py` as a compatibility gate.

- [ ] Test `test_one_file_clean_interpreter`, `test_repeat_build_same_digest`, `test_renamed_upload`, `test_missing_dependency`, `test_wrong_strategy_or_source`, `test_tampered_payload` and `test_offline_no_network`. Deny outbound sockets in the test subprocess. Include a path with spaces and no Prism installation.
- [ ] Add the following proposed command. Keep directory output as the existing default during migration. Reject conflicting owner/format combinations and existing destinations.

```powershell
uv run --frozen python -m prism.app export --run RUN --strategy orb_nifty_1m --execution-owner openalgo --format single-py --out NEW_DIR
```

- [ ] Factor the existing eligibility, config/version/source drift, execution, secret and integrity checks into shared export validation. Preserve `verify_package_manifest` for directories. For single-file output require recorded hashes for all included sources, the selected rule and the tested execution settings. Validate the comparison digest and frozen requirements. Reject unregistered plugins, missing evidence and unresolved imports.
- [ ] Split the existing path loader into a YAML reader and `registry_from_mapping(raw: dict) -> RegistryConfig`. Validate the same one-rule mapping in research and hosted code. Eliminate the requirement for an adjacent YAML file. Retain rule and cost fingerprints, dated terms policy, runtime compatibility and a build format version.
- [ ] Implement `build_single_file(run_dir: Path, strategy_id: str, out: Path) -> Path`. Use an explicit, reviewed list of first-party modules. Generate deterministic UTF-8 Python source with embedded canonical config and readable source literals for the necessary modules. Load verified embedded sources in dependency order under a private package namespace, rewriting only internal import roots at build time. Register modules before evaluating dataclasses. Reject dynamic module discovery, arbitrary user-supplied code, pickles, downloads and file extraction. No duplicated rule formulas.
- [ ] Keep offline-only code such as source revision discovery outside the embedded dependency closure. Exclude credentials, downloaders, historical DB, Prism session/ledger, order gateways and direct broker libraries. Validate host dependencies against a tested compatibility matrix. Fail clearly on unsupported versions. No runtime installation.
- [ ] Stage and verify before publishing a fresh release directory. Emit `orb_nifty_1m_v1_0.py` plus a **local-only** `release.json` containing final file SHA-256, source/component hashes, origin run, eligibility, config/requirements digests and dependencies. Only the Python file is uploaded. Exclude build timestamps, absolute paths and secrets from reproducible bytes.
- [ ] Implement `verify_single_file(script: Path, receipt: Path) -> dict` outside the uploaded script. Compare final bytes against a separately trusted release record before deployment and after upload. Embedded checks detect accidental changes but cannot authenticate a modified verifier. An import must have no side effects. Offline default prints verified metadata and exits. An explicit offline replay accepts a recorded tape and emits decisions without SDK connections.
- [ ] Run the file copied alone with `python -I` from a fresh directory under both supported interpreters. Compare every output decision with Task 4 for ORB and EMA. Check constants, imports, modified code, missing hashes, forbidden data, duplicated builds and the existing directory launchers. A one-file deliverable still requires compatible installed third-party libraries.

### 6. Add observation-only hosting and a separate approval boundary

**Files** — Create `hosted/policy.py`, `test_hosted_policy.py` and `docs/openalgo-hosting.md`. Extend `hosted/entry.py`, `single_file.py`, `export.py` and `app.py`.

- [ ] Test `test_offline_cannot_upgrade`, `test_observe_no_order_client`, `test_expired_approval`, `test_host_renamed_file`, `test_missing_host_identity` and `test_unapproved_digest`. Exercise an offline artifact with all host variables set. Require zero requests.
- [ ] Keep existing backtest outputs immutable. Add a distinct `export --format single-py --purpose observe|sandbox --qualification RECORD` build flow. Its build input is a new qualification record referencing a fresh verified run, never an existing offline package. The record must bind evidence hashes, intended purpose and prior gate results. Deployment approval is issued separately after hashing the built file. Do not clear `offline_only`, accept a CLI force flag, edit the old manifest or infer permission from `CANDIDATE`. Until a reviewed eligibility policy and host binding exist, ship only Task 5. Retain any stricter existing Gate 1 restrictions.
- [ ] Define `check_host_policy(release: dict, approval: dict, now_ts: float) -> str` returning only `observe` or `sandbox` for explicitly permitted qualification releases. Bind external operator-controlled approval to final file digest, host script ID, account alias, strategy fingerprint, purpose, permitted dates, expiry and, for sandbox, dedicated RMS IDs and configuration digest. Require fresh complete evidence, candidate status for order-capable releases, the applicable prior gates and live disabled. Missing, malformed, mismatched or stale evidence blocks new activity.
- [ ] Use a host-managed private approval store and evidence directory outside uploads, preconfigured once per host. This is deployment configuration, not a second strategy upload. Confirm the actual host can support it, compare the installed bytes after OpenAlgo renaming and document the trust boundary. Hosted Python runs as trusted code. If a reliable binding cannot be established, halt at offline replay. An edited script requires a new build and review.
- [ ] In observation mode construct only history and market-data interfaces. Read injected host/API settings without logging values. Validate WebSocket endpoint explicitly. Record actual provider, adapter version, connection quality and clock evidence. Do not instantiate an RMS writer. Test schedule startup, shutdown, restart and evidence retrieval on a mock host before any approved field observation.
- [ ] Compare [History API](https://docs.openalgo.in/api-documentation/v1/data-api/history) `source=api` and explicit `source=db` against the same [Historify](https://docs.openalgo.in/new-features/historify) snapshot. Measure candle publication lag, revision frequency and rate-limit failures. Benchmark p95/p99 delay against existing decision freshness limits. Prefer the same finalized source only if coverage, finalization and latency pass. Otherwise keep history warm-up plus recorded tick bars. No silent source switching.

### 7. Delegate execution without a duplicate trading ledger

**Files** — Add `hosted/rms.py`, `hosted/guard.py`, `test_hosted_rms.py` and `test_hosted_recovery.py`. Refactor reusable validation from `live/rms_client.py` and `live/state.py` as necessary. Update `hosted/entry.py` and the sandbox-only export allowlist.

- [ ] Port Q02–Q11 to injected clocks and fake RMS clients. Include `test_two_scripts_same_pair`, `test_timeout_after_send`, `test_wrong_mode_or_config`, `test_truncated_runs`, `test_ce_pe_shared_budget`, `test_wrong_contract`, `test_restart_after_cutoff` and `test_replacement_run_untouched`. Assert exact request counts and zero direct orders.
- [ ] Specify `reconcile_pair(client, binding: dict, session_date: str) -> dict` over authoritative status, runs, orders, fills, positions and events. Verify both IDs, account, mode, side, expiry, offset, quantity, lot, premium exits, overall limit, product and timings. Use complete paginated evidence or block. Reconcile overnight or unresolved exposure before date rollover, warm-up and new decisions. Confirm actual APIs and isolation on the pinned server build.
- [ ] Assign each limit to one owner. RMS handles premium exits and timed close. Use RMS for shared entry limits only where demonstrated across both IDs. Otherwise keep the smallest hosted guard for shared counts, unresolved intent, remaining budget after fees/reserves, freshness and cutoffs. Derive outcomes from RMS. No independent positions, fill book, exit loop or P&L ledger. If cost or exposure data is inadequate, block entries.
- [ ] Implement `request_start(decision: dict, binding: dict, client, guard) -> dict`. Use an exclusive host-local lock and durable unique intent keyed by account, pair, IST date and decision minute across restarts and script versions. Persist before send, recheck freshness and authority, call only explicit sandbox batch start, bind the returned run ID. Timeout, 5xx, corrupt state or lost acknowledgement means unknown. Never retry blindly. Prevent old and new owners from sharing the pair during migration.
- [ ] Compare expected decision-close contract to actual RMS-resolved contract. Default to exact-match qualification. Dynamic ATM resolution can only be checked after a start unless the deployed API enforces the requested instrument. Block any claim of guaranteed exact routing. If exact pre-entry binding is required and unavailable, stay observation-only. For an approved dynamic-ATM experiment, label it separately, replay with observed resolution-time prices and do not substitute results into the fixed-strike backtest.
- [ ] Keep risk monitoring and reconciliation active when entry authority expires, feed silence occurs or a mismatch appears. Alert the operator, never stop another run or send a compensating order. Confirm closure by run and contract, including partial orders and quantity. A process stop does not close positions. If RMS cannot independently manage exits after script termination, block cutover.
- [ ] Pass `test_hosted_rms.py`, `test_hosted_recovery.py`, `test_rms_client.py`, `test_runner_state.py` and `test_runner_qualification.py`. Repeat Task 5 isolated-file tests on the final embedded adapter. Keep the same signal/feed payload for observation and sandbox. If that payload changes, repeat observation before sandbox use. Verify the old Prism-managed path still tracks its own sessions.

### 8. Reconcile outcomes and run the qualification gates

**Files** — Add `parity/execution.py`, `test_parity_execution.py` and `docs/parity-runbook.md`. Extend `parity/report.py`, `app.py` and `docs/openalgo-hosting.md`.

- [ ] Test `test_ack_is_not_fill`, `test_cross_strike_net_zero`, `test_orphan_order`, `test_missing_execution_evidence`, `test_one_sided_trade` and `test_same_fills_same_paise`. Include rejected, delayed, partial and cancelled orders.
- [ ] Implement `compare_execution(events: Path, rms_snapshot: Path, backtest: Path) -> dict` and `parity execution --events EVENTS.jsonl --rms SNAPSHOT --run RUN --out NEW_DIR`. Join by IDs and exact contract. Show unlinked records on both sides. Compare signal-to-start, start-to-fill, bid/ask at decision and fill, next-open model, quantity, slippage, exit reason/time, costs and net P&L. [Analyzer](https://docs.openalgo.in/new-features/api-analyzer) uses runtime prices. It cannot supply a historical backtest. Never treat a missing quote as a measured spread.
- [ ] Produce one `qualification.json` and human-readable report per release, listing server and SDK revisions, data snapshots, failed sessions and exclusions. Use `PASS`, `FAIL`, `UNMEASURED` per dimension. Missing required evidence blocks promotion. A previous pass is invalid after material changes to rules, feed, adapter, contract policy, RMS settings or host build.

#### Acceptance matrix

| Dimension | Gate and failure response |
|---|---|
| A — Data shape | 100% of evaluated prefixes meet required schema, valid timestamps, calendar, warm-up and field semantics. No unresolved duplicates or silently filled gaps. Reject invalid prefixes and report coverage separately. |
| B — Candle values | Report exact match rates and differing rows. Zero unexplained gaps in required windows. Before scoring, freeze per-rule, per-instrument tolerances using dated tick size or documented index increment and sensitivity sweeps near breakout, crossover and strike boundaries. No universal rupee cutoff. Require explanation and explicit disposition of every decision-changing difference. Unset limits mean unmeasured. |
| C — Signals | 100% agreement on identical ordered inputs and initial state across Prism and the standalone file, including no-signal minutes and restarts. Require nonempty coverage and positive signal fixtures. Separately explain all raw-signal-to-entry differences. |
| D — Contracts | For comparable entries require exact underlying, expiry, strike, CE/PE, quantity, lot and tick terms. Pin the same contract until exit. Wrong or missing contract fails that comparison. Report dynamic-ATM experiments separately. |
| E — Execution | No live orders, duplicate starts, unexplained exposure, unowned interventions, unmatched orders or unresolved exits. Reconcile to the paise on identical fills and fee inputs. Explain model-versus-Analyzer differences by timing, spread, costs and exit rules. No equal-P&L requirement across distinct fills. |

#### Evidence sequence

1. **Offline 4A** — Reproduce Q01–Q11 from the prior plan with fake clocks and sanitized snapshots. Include a regression derived from the failed silence report. Run the full offline commands below. Record coverage and actual failures. This gate does not authorize a field session.
2. **Historical comparison** — Start with 20 completed sessions spanning ordinary days, weekly and monthly expiry, volatile moves, holidays and ATM transitions. Use NIFTY spot 1m, derived 5m, CE and PE nearest expiry at ATM and ±1/±2 strikes plus every held strike through exit. Compare Dhan, broker history and Historify only where present. Record first-seen, end-of-day and next-day revisions where available. Count missing expired contracts explicitly.
3. **Authorized observation** — Validate warm-up, open, reconnect, close and restart with Prism closed. Replay the actual hosted tape. Obtain paired source measurements and approve A–D as applicable before enabling sandbox starts. Prove contract intent offline. Actual RMS resolution remains unmeasured until observed.
4. **Authorized Analyzer 4B** — Use one dedicated pair and one owner. Collect 5–10 completed sessions per release including expiry and actual entries/exits. Extend until required cases occur. Preserve failed sessions in the denominator. Require A–E before retirement. Neither this gate nor a profitable backtest grants live eligibility.

#### Offline gate commands

Run in the project's locked Python 3.12 environment with a fresh short temporary data path. No network-dependent scripts or real credentials in CI. Preserve the existing Windows and Linux matrix.

```powershell
$env:PRISM_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $env:PRISM_DATA_DIR
uv run --frozen pytest tests/option2 tests/probes -q
uv run --frozen python scripts/validate_dhan.py --mock
uv run --frozen python scripts/validate_dhan.py --dry-run
uv run --frozen python scripts/qualify_openalgo.py --mock
uv run --frozen python scripts/probe_contracts.py --offline
uv run --frozen python scripts/probe_openalgo.py --offline
```

Require zero unexpected failures and no skipped required host checks. If a host interpreter is unavailable in CI, record an outstanding host check and run that check separately before release.

### 9. Cut over one strategy at a time

**Files** — Update `README.md`, `deploy/README.md`, `docs/openalgo-hosting.md`, `app.py`, `test_app_cli.py` and `.github/workflows/checks.yml`. Add `test_execution_boundary.py`.

- [ ] Test `test_export_never_starts_session`, `test_foreign_package_rejected`, `test_legacy_session_keeps_tracking` and `test_deprecated_run_fails_closed`. While supported, preserve legacy tracking, scoped authorization checks and historical manifests. An OpenAlgo-owned package never imports a Prism runner or writes a Prism session ledger.
- [ ] Record baseline revision, dirty diff if present, lockfile, server revision, host dependency versions, tested release digests, config and rollback owner. Keep artifacts outside the source tree. Update the README's “only active design” reference when this plan is adopted. Document actual CLI behavior at each release.
- [ ] Before allocating an RMS pair to the new host, disable legacy scheduled starts, reconcile both IDs and all pending intents, verify flat positions and no outstanding orders, then document exclusive ownership. Do not run the legacy path as a parallel order generator. Test side by side with recorded evidence only.
- [ ] After 4B passes for the affected strategy and all former consumers have migrated, deprecate `run` and legacy package generation for a compatibility release. Keep the existing default until the announced breaking release. Require explicit OpenAlgo owner and format for the new file during this transition. A retired command must explain migration and exit without starting anything.
- [ ] Target final CLI — `download`, `data prepare`, `backtest`, `compare`, `parity bars|replay|execution` and `export`. Default new exports to single-file offline verification in the breaking release. Provide an explicit verification command for old directory manifests. Keep installation isolation checks available independently of trading.
- [ ] Rehearse rollback with fixtures. Freeze new entries, retain RMS management and alerts, reconcile by exact run ID and contract, disable the hosted schedule, restore the prior verified artifact and lockfile only after flatness and ownership transfer. Never auto-replay pending intents or restore a second process against active exposure.

### 10. Retire code in dependency order

**Files** — Use the table as the deletion inventory. Paths within `live/` are under `src/prism/`. No row authorizes removal while another workflow uses it. Each row is a separate commit after Tasks 8–9, including equivalent tests, updated docs and CI in the same change.

| Order | Retirement candidate | Replacement and proof before deletion |
|---|---|---|
| 1 | Legacy qualification branches in `live/qualify.py`, `scripts/qualify_openalgo.py` and `scripts/phase3_fakes.py` | Replace the CI mock command with offline hosted release/recovery checks. Port `test_qualify.py` and `tests/probes/test_phase3_routes.py` assertions before dropping old route fixtures. Preserve independent isolation audits. |
| 2 | `live/batch_runner.py`, `live/signal_runner.py` and unused webhook methods in `live/oa.py` | Hosted explicit-mode RMS batch start. The old batch dispatcher is separate from the RMS service. Retain mode, route and rejection checks from `test_batch_runner.py` and `test_signal_runner.py`. |
| 3 | Prism directory package generation, launch template and session-specific file list in `export.py` | Single-file format and a read-only legacy manifest verifier. Separate legacy source lists from the new allowlist **before** deleting packaged modules. Keep prior artifacts immutable and test tampering, owner rejection, offline-only and secret scanning in `test_export.py`. |
| 4 | `live/session.py`, `live/paper_runner.py`, `live/direct_runner.py`, `live/direct_ledger.py` and direct order methods | Only after Prism-started consumers have actually ended. Migrate `test_session_wiring.py`, `test_shadow_and_paper.py`, `test_direct_runner.py` and `test_direct_regressions.py` invariants into equivalent host recovery and sandbox tests. Preserve historical ledgers read-only. |
| 5 | `app.py` run parser/handler, `live/runner.py`, unneeded `live/state.py` and `live/rms_client.py` wrappers | Host owns runtime. Keep pair validation, shared limits, durable intent protection and reconciliation in the hosted adapter. Port `test_runner_state.py`, `test_rms_client.py` and `test_runner_qualification.py`. Delete no state required for unresolved cases. |
| 6 | Old `live/bar_builder.py`, `live/feed_transport.py`, residual `live/oa.py` shims and redundant dependencies | Remove only after shared bar, clock, gap, recording and quote tests pass. Preserve `test_bar_builder.py` and `test_feed_transport.py` coverage. Audit `pyproject.toml` and regenerate `uv.lock` only for proven orphan dependencies. |

- [ ] Before each removal search module imports, string paths, entry points, templates, documentation, test fixtures and deployment commands using `rg -n "prism\.live|live/|qualify_openalgo|phase3_fakes|--execution-owner" src tests scripts deploy config README.md .github`. Repeat with the specific module and symbol names. Include external operator schedules in the cutover inventory.
- [ ] Keep `live/isolation.py` while `scripts/setup_openalgo.ps1`, `scripts/start_openalgo.ps1` or the `paper` audit use it. If relocating it, migrate every caller and `test_isolation.py` together. Keep shared locks, Dhan credential handling, dated contract planning, replay engines used by fixtures, native probes and data provenance unless a separate dependency review proves them redundant.
- [ ] After each row run the full offline gate with the updated CI commands. Ensure every remaining default CLI import works without retired modules. Run new and historical verification fixtures. Check generated uploads for absent legacy imports, credentials, database clients and direct order paths. Revert the individual change on regression.
- [ ] Rebuild preparation and research manifests after source changes. The current code fingerprint covers all `src/prism/**/*.py`, so deleting a runner can invalidate an old preparation. Preserve old snapshots and their pinned environments for reproduction. Requalify affected new builds rather than weakening source checks.

## Definition of done

- [ ] One selected backtest produces one independently verifiable Python upload, with no local Prism runtime dependency. Prepared offline artifacts still cannot trade.
- [ ] A second engineer reproduces the A–E report from archived evidence and identifies the first difference without access to a broker.
- [ ] The approved ORB and EMA sandbox releases run separately with Prism closed. Host restart, feed failure, ambiguous acknowledgements, contract mismatch and end-of-day closure are demonstrated. All applicable gates pass individually.
- [ ] OpenAlgo remains authoritative for execution. No retired session has outstanding exposure, no duplicate process or ledger is required, and rollback has been rehearsed.
- [ ] The retained suite and CI pass. Independent research, verified option reconstruction, historical releases, coverage checks and integrity tests remain usable. Live deployment remains outside scope.
