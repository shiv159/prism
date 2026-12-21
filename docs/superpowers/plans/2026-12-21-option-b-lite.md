# Prism Option B Lite implementation plan

**21 December 2026 · Design and acceptance criteria · Gate 1 HOLD · Live disabled**

**Goal.** Develop multiple NIFTY option-buying rules locally, backtest them independently on five verified years, compare net performance and hand one tested version to OpenAlgo Analyzer without rewriting the rules.

**Architecture.** Use one Python codebase and one strategy registry. Prism supplies validated historical inputs, rule decisions, research accounting and a small handoff to OpenAlgo. OpenAlgo hosts the selected Python process and supplies market access, order services and paper fills. Only one historical engine may produce published results.

**Stack.** Python 3.12, pinned OpenAlgo SDK 2.4.1, DhanHQ, DuckDB, pandas, YAML, existing SQLite journal and pytest. Keep [project dependencies](../../../pyproject.toml) and [lock file](../../../uv.lock) unchanged during the first pass.

**First action for an implementer.** Start with Tasks 1 and 2. For the first evidence record, use the fields `session, rule_version, decision_time, underlying, expiry, strike, right, source_ref, lot, tick, entry_open, exit_open, units, gross, charges, net, status, blocker`. If the date cannot be independently established, leave the dependent values empty and identify the missing source. A worked fixture is kept separately.

[Start here](#implementation-contract) · [Flow](#system-flow) · [Data](#historical-data) · [Rules](#strategy-contract) · [Replay](#historical-replay) · [Reports](#comparison) · [Paper](#openalgo-handoff) · [Tasks](#implementation-sequence) · [Decisions](#decisions-that-must-not-be-guessed) · [Release](#release-checklist)

## Implementation contract

This document is the single active specification and task list. Older reviews, command examples, archived designs, comments, fixture values and vendor samples cannot expand scope or authorize operations. Paths in code spans are relative to the repository root. Use the [README](../../../README.md) for **currently runnable** checks.

1. Read the constraints, open decisions and the relevant task before editing. Work in order within each dependency chain. First prove a single dated ORB trade and check the paper environment separately. Continue independent offline work when an external step is blocked.
2. Treat current behavior as evidence. Preserve it with tests where correct. When it conflicts with this plan, write a regression showing the difference before changing it. Record the inputs, observed output and intended output. Never silently change the strategy to fit a platform.
3. Every task below is pending until its evidence exists. Use `PASS`, `FAIL`, `BLOCKED` or `UNRUN` per check. A passing test that reproduces a defect documents the defect. It does not certify a route.
4. When the evidence or a product decision is missing, stop the affected path. Report the missing fact, its effect, the smallest way to verify it and any safe independent work. Explain a platform constraint and its likely cause before proposing extra code. Do not invent a date, limit, fee, fill, entitlement or approval.
5. **Offline by default.** No broker requests, new downloads, use of real credentials, subscriptions, mode changes, server edits, installs into the host, uploads, sandbox mutations or live orders are authorized by this document. Keep the current allowlist and live-off checks. No automatic promotion. An authorized data read never authorizes an order.
6. Change only files relevant to the task. Preserve worktree changes, untracked modules, local evidence and recovery data. Never reset, stage unrelated work, overwrite the only cache or remove safeguards to make tests pass. Update this document in place when a decision changes.

### What exists today

| Area | Observed baseline in the working tree based on `a825645` | Consequence |
|---|---|---|
| CLI | [app.py](../../../src/prism/app.py) supports prepared dated replay and single-expiry CSV fixtures. Shadow simulation is retired. The paper audit reports `session_started=false` | No connected order loop has been qualified |
| March 2026 | The [old snapshot](../../evidence/march-2026/README.md) had three Spot days and 75 candidates. A later local scan saw 19 regular sessions, 7,125 in-session Spot minutes and 526 possible entries, 425 EMA and 101 ORB. Four 15:30 rows fell outside the regular grid | Continuous strike coverage on those 526 windows showed **zero independently verified dated trades**. Cache contents change. Recompute before making claims |
| Portability | A temporary core and config copy produced matching 526 candidate signals under the two local interpreters | Useful import and signal check only. Host execution, protection, order flow and fills remain unverified |
| Replay | [portfolio.py](../../../src/prism/backtest/portfolio.py) is the current engine. [runner.py](../../../src/prism/backtest/runner.py) delegates. The [SDK experiment](../../../scripts/probe_native_options.py) uses invented fixtures | Retain the existing engine until the replacement test passes. Do not maintain two production engines |
| Paper | Direct dispatcher, journal and fake tests exist. Local OpenAlgo server source was reviewed at `675d43a`. The allowed `dhan_sandbox` connector simulates ticks | Mock checks can certify wiring only. Genuine paper validation is blocked |

### Boundaries and reasons

| Need | Reuse first | Smallest Prism responsibility |
|---|---|---|
| Historical prices | Dhan Spot and expired rolling options, existing DuckDB and download log | Resolve dated identity, verify continuity and preserve provenance |
| Calendar, symbols, indicators, charges and analytics | OpenAlgo SDK through `core/reference.py` and `core/indicators.py` | Pin versions, check effective dates and translate fields. Surface unsupported terms or analysis errors |
| Research | SDK `bt.backtest()` when it meets the replay tests | Supply Spot decisions and dated option inputs. Retain current replay if required for correctness |
| Paper market data | OpenAlgo history and fresh option quotes. Reuse existing stream adapter only where required | Completed bars, time and identity checks, missed events and strategy state |
| Hosting and execution | OpenAlgo Python Strategies, scheduling, broker integration, books, supported order operations and Analyzer | Launch one tested rule, enforce strategy-specific limits and reconcile owned actions |
| Comparison | Existing local reports plus SDK analytics where equivalent | Equal inputs, independent balances, explicit coverage and evidence gates |

**Excluded from this release.** No custom broker connector, gateway server, exchange emulator, second paper book, live toggle, batch or webhook expansion, new RMS, custom scheduler, UI, cloud service, optimization framework, tick recorder, parallel shadow portfolios, shared capital, simultaneous paper strategies, unattended recovery, shorts, spreads or other indices. A concurrent signal observer and SDK tick capture are optional later work. Neither is an acceptance requirement. Compare other rules by local replay after verified data arrives.

## System flow

```mermaid
flowchart TD
    A["Spot bars and calendar"] --> B["Generate candidates from closed bars"]
    B --> C["Plan required option windows"]
    D["Rolling prices and dated evidence"] --> E{"Identity and coverage verified?"}
    C --> E
    E -->|No| F["Show gaps and withhold ranking"]
    E -->|Yes| G["Replay one account per rule"]
    G --> H{"Comparable complete runs?"}
    H -->|No| F
    H -->|Yes| I["Compare after costs and risk"]
    I --> J{"Select one tested version?"}
    J -->|No| K["Keep research results"]
    J -->|Yes| L["Export frozen package offline"]
    L --> M{"Paper gates and approval passed?"}
    M -->|No| N["Hold and report blocker"]
    M -->|Yes| O["OpenAlgo hosts one Analyzer session"]
    O --> P["Reconcile fills and explain differences"]
```

The first pass estimates data needs. Replay evaluates the same rule chronologically using only information available then. A later gap may invalidate evidence. It must never remove a losing candidate from the denominator or alter an earlier decision.

## Historical data

### Inputs and identity

Keep the raw store outside the source tree. Use read-only DuckDB connections for planning, testing and scoring. A separately approved refresh publishes a new immutable snapshot after validation. Preserve the old one. No new database or permanent table is required for the first pass.

| Input | Required fields and validation |
|---|---|
| `index_1m` | Key `underlying,ts`. NIFTY Spot, NSE_INDEX, Dhan ID 13 for the reviewed fixture. Validate the mapping at acquisition. OHLC, volume and open interest stay as received. Index volume cannot stand in for traded volume |
| `opt_rolling_1m` | Raw key `underlying,expiry_flag,expiry_code,rel_strike,opt_type,ts`. Preserve actual `strike`, `spot`, OHLC, volume, IV and OI. Normalize CALL/PUT to CE/PE once at ingestion |
| `download_log` | Preserve endpoint, parameter hash, rows and recorded time. Bind input files or snapshot content hashes, source revision and calendar to each run. The log alone cannot prove a series maps to a date |
| Expiry registry CSV | `session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref`. Key is the first four fields. Use `load_expiry_registry` and `ExpiryVerification` in [contract_planner.py](../../../src/prism/data/contract_planner.py) |
| Contract terms CSV | `session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref`. Unique first five fields. Positive integral lot and supported step, positive decimal tick, effective listing and attributable evidence. Dates are ISO YYYY-MM-DD |
| Validated view | Unique `underlying,expiry,strike,opt_type,ts` with observed OHLCV, source keys, verification and terms. Build in memory or a temporary query. Do not collapse different expiry dates at the same minute |

A relative series answers “which strike is ATM at this instant?” The [Dhan format](../../reference/dhan-api-docs.md#historical-rolling-options-data) uses WEEK or MONTH, codes 1/2/3 for near/next/far, relative offsets and observed strike. Its sample response lacks the absolute expiry. An SDK calendar, symbol formatter or a daily listing can narrow the possibilities. A daily listing alone cannot distinguish two matching contracts in a rolling feed.

1. Generate the expected trading dates independently of cache contents. Use effective exchange sessions, holidays, exceptional closures and expiry shifts. Reject unsupported special days explicitly. A whole absent session is a gap.
2. Resolve the **nearest actually listed eligible** expiry for the session before selecting a strike. Include expiry day only with proof of tradability. If the nearest mapping is uncertain, stop. Never jump to a later expiry because its data happens to be complete.
3. Require traceable evidence for the provider series and date, such as an authoritative dated series mapping or independently dated matching intraday observations that uniquely distinguish the candidates. Check both weekly and monthly overlap, holiday shifts and rollovers. Test March 2 and March 30 explicitly, including the WEEK/1 rows around March 25, 27 and 30. Do not infer that WEEK/1 equals MONTH/1.
4. Accept only `VERIFIED` with a nonempty, reviewable source and reference. Reject `UNVERIFIED`, `AMBIGUOUS`, duplicate registry keys, expired dates, missing terms and contradictions. Keep source evidence accessible outside the repo. If it cannot be obtained, mark the period incomplete and assess a dated provider before scaling.
5. Resolve the effective strike step for the chain before computing strikes. Match the chosen strike and right to listed terms. Verify quantity and tick per contract. Reconstruct each minute by **actual observed strike and verified expiry** across relative offsets. Collapse identical overlapping source rows with provenance. Quarantine conflicting observations, invalid timestamps, invalid OHLC, unverified price spikes or mixed identities. Record missing intervals.
6. Use only observed prices. Reject estimated, synthetic, forward-filled, zero-volume or non-finite option bars. Require `0 < low <= min(open,close) <= max(open,close) <= high`. No Black-76 interpolation, stale forced sale, replacement contract or invented liquidity. A zero index volume alone does not invalidate a Spot close.

### March evidence reviewed 22 December 2026

The read-only NIFTY cache check found 19 Spot sessions and 112,073 option rows, all WEEK/1. No duplicate minute/right/strike keys appeared. March 27 lacks all option observations from 09:15 through 09:18 IST. Check whether a required window intersects the gap before requesting more data. Four extra Spot rows at 15:30 IST on March 5, 6, 18 and 25 fall outside the regular grid.

Use the [NSE Tuesday schedule](https://nsearchives.nseindia.com/content/circulars/FAOP68747.pdf), [F&O holidays](https://archives.nseindia.com/content/circulars/FAOP71777.pdf) and [March expiry revision](https://nsearchives.nseindia.com/content/circulars/FAOP71876.pdf) to identify candidate expiries of March 2, 10, 17, 24 and 30. The revision explicitly confirms the shift from March 31 to March 30. These dates alone cannot populate the verified registry. For March 25, 27 and 30, compare WEEK/1 with independently dated observations for March 30 and the next listed weekly expiry at identical minutes, rights and actual strikes. Require a unique match and keep the source reference. Apply the same check to March 2 and each rollover.

The cached WEEK/1 calls and puts both recorded ₹0.05 closes on precisely those five dates. This pattern is consistent with expiry but cannot identify a contract. The fresh planner found continuous fixed-strike data for all 526 candidate windows despite the March 27 gap. Zero windows qualify for verified scoring without the registry.

For an authorized connectivity retry outside market hours, use the following from the repository root. It checks March 9 Spot then a WEEK/1 ATM call, stops at the first failure and writes redacted diagnostics only. A pass establishes API access and response shape only. The earlier December 22 attempt stopped at DNS resolution before authentication; the subsequent retry below passed `2/2` (`fingerprint=3debb7b3c611`, `C:\trading\prism-data\dhan-validation\verify-20261221T190253Z`).

```powershell
$env:PRISM_SECRETS_DIR = 'C:\trading\prism-secrets'
& 'C:\trading\prism-data\venv\Scripts\python.exe' scripts/validate_dhan.py --verify-only --confirm-read-only-budget 2
```

**Connectivity, Bhavcopy expiry mapping, and March replay update (22 December 2026, IST 00:31–00:41).**
- **Dhan access (read-only).** `--verify-only` passed `2/2` (750 rows each for `2026-03-09` intraday Spot and `WEEK/1` ATM CE, `toDate=2026-03-10`). `GET /v2/profile` returned `HTTP 200`, `dataPlan=Active`, `dataValidity=2027-01-19 23:59:59.0`, `tokenValidity=23/12/2026 00:19`, `activeSegment=E, D, C, M, `. Raw `/v2/charts/rollingoption` keys remain `close, high, iv, low, oi, open, spot, strike, timestamp, volume` (no absolute expiry field).
- **NSE UDiFF F&O Bhavcopy verification.** Downloaded 19/19 official March 2026 archives (`BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip`, SHA-256 manifest in `C:\trading\prism-data\evidence\nse-bhavcopy-2026-03\manifest.json`). Across all 19 cached NIFTY `WEEK/1` sessions: `09:15` opens matched `286/286` (±₹0.05; runner-up expiries `0/264`), day H/L bounds held `564/564`, 375-bar volume ratios were `0.999977–1.000000`, `NewBrdLotQty=65`, `XpryDt == FininstrmActlXpryDt`, near-ATM strike step `50` (far wings on `2026-03-30` expiry include `200/500/900/1000` gaps), and `0` non-₹0.05 prices (`NSE/FAOP/67135` uniform ₹0.05 index-option tick). Mapped expiries: `2026-03-02` (`03-02`), `2026-03-10` (`03-04..03-10`), `2026-03-17` (`03-11..03-17`), `2026-03-24` (`03-18..03-24`), and `2026-03-30` (`03-25, 03-27, 03-30`, confirming the `NSE/FAOP/71876` shift from March 31).
- **WEEK/1 vs MONTH/1 probes (`C:\trading\prism-data\evidence\dhan-expiry-probe-2026-03\`).** Four read-only `fromDate == toDate` `ATM CALL` queries confirmed: `2026-03-02` `MONTH/1` maps to `2026-03-30` (`0/375` OHLC overlap with `WEEK/1`, `09:15` open `461.20` vs `116.65`); `2026-03-25` and `2026-03-30` `MONTH/1` both map to `2026-03-30` (`375/375` exact OHLCV match with cached `WEEK/1`); `2026-03-27` `WEEK/1` returned `371` rows (`09:19–15:29`), identical `371/371` OHLCV to cache, proving the `09:15–09:18` gap is vendor-side.
- **Data-quality caveat.** Across 375-bar `WEEK/1` series vs NSE Bhavcopy, `44` highs were undercounted (max ₹27.60 on `2026-03-10 24150 CE`: `175.00` vs `202.60`, `volR=0.9999999`; `2026-03-02 24850 CE`: `214.20` vs `239.20`) and `32` lows were overcounted (max ₹5.60 on `2026-03-19 23250 PE`), consistent with rare extreme opening prints omitted from 1-minute bar aggregation. EOD Bhavcopy matching is attributable dated evidence, not minute-by-minute dated vendor history.
- **Offline pipeline on external evidence pack (`C:\trading\prism-data\evidence\march-2026-verified\`).** `data prepare` exited `0` (`VERIFIED_READY`, `19` sessions, `7,125` Spot rows, `112,073` raw option rows, `526/526` ready candidates, `13` March 27 series flagged `missing` due to the 4-bar vendor gap; run `march-2026-prep-20261221T190915Z`). `backtest` + `compare` exited `0` (`march-2026-bt-20261221T190955Z`, `residual=0.0` on all 19 days for both rules, `note_grouping_delta` surfaced, `ema_nifty_1m` 84 trades gross −₹6,769.75 / charges ₹5,846.13 / net −₹12,615.88 / MaxDD ₹30,286.10, `orb_nifty_1m` 20 trades gross ₹695.50 / charges ₹1,451.20 / net −₹755.70 / MaxDD ₹12,220.01; both `REJECT` due to `daily_loss_breached` −₹5,453.68 / −₹5,396.37 vs ₹5,000 cap; ranking `REFUSED`). Hand-checked first dated ORB trade: `2026-03-02` `orb_nifty_1m` v1.0, `24950 CE` expiry `2026-03-02`, decision `09:33` close (`24964.15` > OR high `24958.80`), buy `09:34` open `104.80` (`104.90` w/ 2 ticks), `loss_limit` signal `10:36` close, sell `10:37` open `25.80` (`25.70` w/ 2 ticks), qty `65`, gross −₹5,148.00 (₹13.00 slippage included), charges ₹52.77 (₹40.00 + ₹12.77), net −₹5,200.77. Candidate count reconciliation: `orb` `102` raw (`101` `<15:00` + `1` `>=15:00`), `ema` `436` raw (`425` `<15:00` + `11` `>=15:00`). No orders placed; OpenAlgo mode unchanged.

### Acquisition and scale

- Start with cached Spot minutes, generate each configured rule's candidates, plan the union of required strikes and rights through the possible exit deadline and subtract verified cache coverage. Forecast offsets from Spot only for planning. Recompute per period. A historical ±4 band with one offset of padding was an estimate, never a completeness guarantee.
- The supplied reference describes up to five years, one day per rolling request and up to ATM ±10 for near index contracts versus ±3 for other coverage. Confirm entitlement, date boundaries, units, supported series and actual response limits before budgeting. Print missing slots, estimated requests, bytes and unresolved inputs. Never send from the planner.
- Retain the independent ten-call historical probe and seven-slot March preflight limits. Preflight reserves a persistent slot before sending, has zero retries, bars weekdays 08:55–16:00 IST inclusive without override and cannot write to the market database. Block the overlap probe without dated evidence. Omit the clock probe without a verified security ID. Unused slots do not authorize requests.
- Process one calendar month per read plus declared warm-up. Maintain cash, pending exposure, running peak, drawdown and journal identity across partitions and rollovers. Reset session counters and session-only indicators on a new verified day. Warm-up rows never score twice. Save completed partition state with its manifest or deterministically replay from the start. Refuse resume after any input, terms, code, cost or configuration change.
- Verify one dated trade, an expiry transition, all expected March sessions for both strategies, one year and then five years. For each stage record exact dates, expected and scored sessions, missing days, runtime, peak memory and disk usage. A generated five-year fixture proves processing capacity only.

## Strategy contract

Keep the existing [definitions](../../../config/strategies.yaml), [registry](../../../src/prism/core/registry.py), [decisions](../../../src/prism/core/decisions.py) and [strike resolver](../../../src/prism/core/strike.py). Add one small context module if needed. Accept trusted, explicitly registered Python functions only. YAML selects a known rule and validates its parameters. Reject arbitrary imports, code expressions, duplicate IDs, missing fields, non-finite numbers, unknown keys, invalid periods, unsupported combinations and any live-enabled setting.

### Interfaces to implement

| Name | Contract |
|---|---|
| `DataRequirements` | Prior trading sessions, minimum completed bars by interval, indicator initialization and reset policy. ORB and EMA use the current session only |
| `StrategyContext` | Read-only session date, `as_of_ts` in UTC seconds, current closed Spot history, requested prior sessions, requested derived bars and effective strike step. No future data, order handles, account, secrets or wall clock |
| `resolve_rule(defn)` | Bind validated parameters and requirements once. One registration per rule kind in `core/registry.py`. No rule-specific branches in CLI, planner, replay or host |
| `evaluate_context(defn, context) -> EvaluationResult` | Ordered candidate list, `ready` and `reason`. The list is the current-session prefix through the watermark. Callers process each newly closed minute once. A ready empty list differs from `warming_up` or `history_incomplete` |
| `SpotSignal` | Retain `ts,direction,side,strike,decision_close,stop_spot,target_spot,reason`. `ts` is the bar open. `direction` is +1 CE or −1 PE. The decision time is the bar close |
| `LockedContract` | Preserve `underlying,expiry,strike,opt_type,lot_size,tick_size,exchange,product`. Identity is the first four values. Verify the listed symbol against that identity before any action |
| `evaluate_exit_trigger` | Shared underlying exit logic with `signal_bar_ts` and `earliest_fill_ts`. Keep premium protection and venue execution distinct |
| Legacy callers | Adapt `evaluate_definition(defn, session_spot)` and old strategy constructors for single-session rules. Reject prior-history rules when context is absent. Preserve `run_independent_backtests` and `build_comparison_report` |

**Parity rule.** When code version, effective configuration, completed inputs, terms, prior fills, pending state and clock are matched, both paths must emit the same decision, selected contract, units, thresholds and skip reason. Compare candidates before portfolio filters. Compare account decisions only with matched state. Never force Analyzer to reproduce historical fills.

**Identity.** Version the schema. Canonicalize configuration as sorted UTF-8 JSON with normalized decimal strings and times. Compute a SHA-256 fingerprint of effective strategy parameters, requirements, selection, execution and risk settings. Store code and data fingerprints separately. Keep secrets and machine paths out. Use a stable decision ID from session, strategy ID and version, config fingerprint, underlying, bar-open timestamp and direction. Allow at most one candidate per rule per minute. For mutations use an additional unique key for environment, account, session, owner, decision, action and persisted ordinal. A retry cannot mint a new ordinal for the same uncertain intent.

### Rule definitions

| Rule | Entry from completed NIFTY Spot minutes | Stop and target |
|---|---|---|
| `orb_nifty_1m` v1.0 | First 15 contiguous bars from 09:15 through 09:29 IST. Strict close above the range high gives CE, below low gives PE. Boundary equality is inside. Clear the latch inside. Suppress successive same-side signals. Preserve the existing side filter and latch behavior even if a candidate fails account checks | Opposite range boundary. Target = decision close + direction × 2 × absolute distance to stop |
| `ema_nifty_1m` v1.0 | OpenAlgo `ta.ema` on current session closes with fast 5 and slow 15. Use two finite consecutive differences. Previous ≤ 0 and current > 0 gives CE. Previous ≥ 0 and current < 0 gives PE. No cross from equality alone | Distance = close × 0.002. Stop = close − direction × distance. Target = close + direction × 2 × distance |
| `previous_day_breakout` test fixture | Opt-in proof of extensibility. Use two consecutive completed current-day closes. Previous ≤ prior trading high and current > high gives CE. Previous ≥ prior low and current < low gives PE. Require the full prior trading session | Opposite crossing-bar extreme. Skip zero risk. Use 2R. Keep disabled by default |
| VWAP | Deferred until a specific traded volume source exists in both historical and paper inputs. A futures-based rule needs its own identity, contract roll and validation | Do not assign volume to the index or quietly change the input |

**Add a strategy.** Write one pure callable, declare its requirements and parameter validation, register it once, add one versioned configuration and fixtures. Prove prefix stability, restart equivalence and package parity. A rule requiring new execution semantics is a scope decision. Do not patch each runner.

**Existing Python API.** Reuse `load_strategy_registry`, `StrategyDefinition`, `CustomPythonStrategy` and `verify_causal_rule`. Keep the existing single-session adapter behind the registry. Extend prefix validation to context-aware rules. The registry owns the trusted mapping from kind to callable. Keep `mode_expected: sandbox` and every `live_enabled: false` guard. Split legacy route settings from the tested strategy fingerprint. Preserve the full runtime policy separately in the release manifest and reject unauthorized changes.

### Clock and contract selection

- Store UTC epoch seconds at minute open. Use Asia/Kolkata for calendar and cutoffs. A bar spans `[t,t+60)`. Its OHLC is available only at `t+60` after finalization. A 09:30 bar first contributes at 09:31. Ignore the live forming bar.
- Regular full input runs from 09:15 through 15:29, 375 opens. Separate any extra 15:30 rows. The March decision fixture needs 355 contiguous opens through 15:09. A 354-minute input fails. Require the full prior session when deriving previous-day extremes. The 375-minute independent NFO clock belongs only to the native experiment.
- Align five-minute groups to the session start. The 09:30–09:34 group first exists at 09:35 with all five minutes present. Use the previous **trading** session, including holiday gaps. Never forward-fill a gap. Distinguish normal early warm-up from missing required history.
- Default to ATM. Allow integer offsets −2 through +2. With step 50 at 25,025, ATM is 25,050 CE or 25,000 PE. Positive means OTM, higher for calls and lower for puts. At 25,000, +1 yields 25,050 CE or 24,950 PE. Use the same function everywhere.
- Lock at the **decision close**. A move from 25,024 to 25,026 after choosing 25,000 CE cannot change the order to 25,050 CE. Maintain the same expiry, strike and right for all quotes, marks, stops, exits and reports. No automatic roll while holding.
- Use one pending entry or open position per independent strategy. No pyramiding, reversal or same-decision re-entry. Consume conflicting candidates with a reason. No new entry while an exit, cancellation, prior exposure or intent remains unresolved.

## Historical replay

### Defaults and limits

Use [strategies.yaml](../../../config/strategies.yaml) as the baseline for experiments. Capital ₹50,000 **per strategy**, one lot, ₹20 brokerage per executed order under the current model, two adverse ticks per side, daily loss ₹5,000, five ORB or ten EMA filled entries per day. Current fixture lot 65, step 50 and tick ₹0.05 are examples. Always resolve dated terms. A positive partial entry counts once at first fill. A rejected or never-filled order does not count.

Bind explicit permitted research overrides before fingerprinting. Reject contradictory duplicate settings. Use one source for common execution defaults and preserve validated strategy-level risk limits. Keep all safety ceilings in force. Never substitute defaults for explicit zero brokerage or zero slippage. Paper uses the frozen settings with no parameter overrides.

| Time IST | Required behavior for a regular session |
|---|---|
| Before 15:00 | Decision and entry dispatch must both be strictly before the entry cutoff. A 14:59-labelled candle closing at 15:00 is too late |
| 15:00 | Freeze entries and cancel outstanding entry remainders. Reconcile late fills and protect confirmed units |
| 15:05 | The 15:04 candle closes. Queue the scheduled exit if still exposed. An independent timer initiates the same action if data stops |
| By 15:10 | Verify zero positions, working orders and unknown intents. A final historical open at 15:10 can satisfy the deadline if valid. Record any delayed exit. A missing closeout is unresolved |

Permit earlier validated times only in order `entry_until < exit_at < square_off_cutoff`. Never extend a cutoff to recover a missed trade.

### Event order

```mermaid
flowchart TD
    A["Close Spot minute t"] --> B{"Already exposed?"}
    B -->|Yes| C["Check stop, daily loss, target and time"]
    B -->|No| D["Evaluate candidate and enforce entry rules"]
    C --> E["Queue exit if triggered"]
    D --> F["Lock exact contract and reserve cash if eligible"]
    E --> G["Process next minute open"]
    F --> G
    G --> H{"Valid observed price?"}
    H -->|Yes| I["Apply fill, fees and state"]
    H -->|No| J["Miss entry or retain exit and flag gap"]
    I --> K["Evaluate completed minute including entry minute"]
    J --> K
```

1. Drive replay from the expected session grid. At boundary `T` finalize the prior Spot bar and any marks available through it. Consume the prior minute's decision once. Handle existing exposure and risk before considering an entry. Always advance rule state even when trading is blocked.
2. At the open labelled `T` apply due fills using only the locked contract's observed open and cash available at that boundary. Use no high, low, close, full-minute volume or proceeds from later in the minute to decide whether to buy. Do not use same-boundary exit proceeds to fund a new entry.
3. Model BUY at open + ticks × dated tick and SELL at open − ticks × dated tick. Reject an invalid or nonpositive result. Use decimal arithmetic or integer ticks. Reserve full premium plus applicable fees before accepting exposure. If cash is insufficient, record `insufficient_cash`. Do not silently reduce size.
4. A historical entry requires exactly that scheduled open. An absent open means a missed entry, never a later buy. Validate full-bar quality separately once available. A zero-volume or otherwise invalid minute cannot support a verified fill. Quarantine the affected evidence and mark the run incomplete. Never feed later quality information back into earlier signals or promote a counterfactual trade.
5. Process the completed entry minute after the opening fill. For CE use Spot low ≤ stop, for PE Spot high ≥ stop. A target needs a close ≥ CE target or ≤ PE target. The shared priority is stop, daily loss, target, scheduled exit. One exit intent per exposure. Separate the reason from any independent halt flag.
6. Queue a triggered sale for the next open. If missing, retain the position, reservation and pending exit. Take the first valid observed open through the cutoff for diagnostics, record delay and invalidate ranking. A missing mark is unknown risk. Never value it at zero or the previous price. If unresolved at cutoff, stop scoring later sessions, retain exposure and continue diagnostics only.
7. Proposed shared risk basis for offline tests is session opening equity minus current net marked equity, including accrued charges. Use observed premium close for replay and verified fresh executable bid for paper. Latch on loss ≥ configured cap for the rest of the day. Stop entries, handle cancellations and exit owned exposure. Validate the basis before external use. A threshold cannot guarantee a maximum realized loss.
8. The current paper engine also uses an emergency premium stop. A minute low through its trigger cannot prove stop-limit fill, price, sequence or whether the low preceded a paper fill. Identify these cases separately, show sensitivity and withhold deployment-equivalent claims pending the approved handling below. Do not silently ignore them or count a trigger as a fill.

**Hand-check fixture.** At 09:31 a completed 09:30 ORB bar selects a 25,000 CE. Buy 65 at the observed 09:31 open of ₹110. A Spot stop during 09:31 queues sale at 09:32 for ₹105. With zero slippage gross is −₹325. At two ₹0.05 ticks per side the fills become ₹110.10 and ₹104.90 and gross is −₹338. The ₹13 difference is already included. Brokerage and statutory charges remain separate. These are invented prices for regression testing.

### One engine decision

Run [the native probe](../../../scripts/probe_native_options.py) and the existing replay against identical fixtures and then the same verified month. The probe currently assumes a dedicated NFO clock and can share cash and symbol state. Its success on a single invented trade cannot select it.

- Require isolated solo and batch results, complete supported clock, locked contracts, no stale marks, correct entry-minute stop, missing-open handling, exit timing, cash, loss limits, dated costs, quantities and drawdown. Compare every decision and fill, with monetary reconciliation to the paisa after the same rounding policy.
- Prefer native `bt.backtest()` only if these pass using supported interfaces and the adapter removes maintenance. Record the selected version and comparison. If it fails or requires duplicating execution logic, keep `portfolio.py` as the sole scoring path. Keep probes offline. Never average engine outputs or silently switch on a failed run.
- Both engines model historical execution. A next-open proxy cannot establish whether a specific bounded paper LIMIT order would fill. Report the difference. If implementation requires changing the policy, stop for a decision.

## Comparison

Run each strategy separately against the same scored dates, source snapshot, expected sessions, starting cash, execution policy and fee model. Declare per-rule risk differences in the comparison. Never pool balances, compound across strategies or report the sum as a single-account return. Changing batch order must leave each result identical to its solo run, excluding run metadata.

### Required outputs

Use a fresh directory outside the repo per run. Target filenames below describe artifacts to implement. Preserve old JSON consumers until versioned migration tests pass. Reject writes to an existing run directory. Keep full precision internally and round at documented charge and reporting boundaries.

| Output | Minimum contents |
|---|---|
| `manifest.json` | Schema version, run ID, source revision plus hashes of actual local files, strategy IDs, versions and normalized configuration, calendar, inputs and evidence hashes, SDK and Python versions, engine, assumptions, date ranges, warm-up, risk, capital, costs, variants tried and evaluation policy |
| `decisions.jsonl` | Run and decision IDs, source and timestamps, rule readiness, candidate or skip, direction, reason, Spot close, locked identity and terms, units, stop and target, order link and decision outcome |
| `trades.csv` | Decision and order links, entry and exit timestamps, planned and actual prices, quantity, exit reason, delays, gross, brokerage, statutory costs, included slippage and net. Keep partial-fill detail in the journal |
| `coverage.json` | Expected and complete sessions, missing dates and bars, candidates, filtered reasons, eligible attempts, priceable attempts, misses, invalid prices, gaps, quarantines, stale marks, protection ambiguity, delayed exits and unresolved exposure |
| `equity.csv` and `daily.csv` | Timestamped cash, reserved funds, marked open exposure, accrued charges, equity, peak and drawdown. Daily opening and closing balances, orders, limits, exceptions and reconciliation residual |
| `comparison.json` | Side-by-side strategy totals, monthly and annual breakdown, eligibility and reasons, stress results, ranking or explicit refusal. Show a concise table in the CLI |
| `paper.json` | Separate approved session identity, source, Analyzer status, decision IDs, submissions, fills, stop coverage, rejections, discrepancies versus matched replay, order and position reconciliation and final status. The durable journal remains authoritative for recovery |

**Accounting.** Use gross = sum of sell value minus buy value for matched units. Net = gross minus brokerage and statutory charges. Charge slippage once in fills. Compute costs using dated `NFO_OPT` inputs through `core/reference.py`. Confirm order aggregation and contract-note rounding before accepting evidence. A local two-trade SDK example produced ₹119.38 summed individually versus ₹118.39 combined. Do not choose the cheaper result. Compare a dated reference note, document grouping and reconcile to ₹0.01. Keep any daily rounding adjustment visible and allocate it deterministically to the final closed trade for report reconciliation once the policy is approved.

- Equity = cash after booked flows plus open marked value minus unbooked accrued costs. Reservations reduce available cash once. They do not reduce equity again. Closing flat cash must equal opening cash plus daily net P&L. Unknown marks or unexplained cash differences block ranking.
- Net return = net P&L / starting capital. Net win rate = positive-net closed trades / all closed trades. Include break-evens in the denominator. Expectancy = net P&L / closed trades. Profit factor = sum of positive net results / absolute sum of negative net results. Show unavailable ratios as null with a reason.
- Track average win and loss, worst day, losing streak, capital used, maximum drawdown in rupees and percentage from each prior positive equity peak, time to recovery and unrecovered peaks. Include open marks and starting capital. Preserve peaks across month and year boundaries.
- Count candidates before account filters. An eligible attempt passes time, side, position and known risk checks before price availability. Record missing identity separately even if no price lookup can run. Report priceable / eligible and observed / closed separately. A zero denominator never yields 100%. Missing observations cannot improve eligibility.

### Selection policy

Apply precedence top to bottom. Display all rows and reasons even when a ranking is refused. Never label an in-sample positive run or the current 30-trade heuristic as qualified.

| Status | Trigger | Effect |
|---|---|---|
| `INCOMPLETE` | Missing required dated evidence, coverage, marks, eligible opens, exits, accounting or unresolved execution ambiguity | Suppress ranking for the entire affected comparison |
| `REJECT` | Complete evidence shows a frozen risk limit breach or failure of predeclared performance criteria on the proper test | Display diagnostics only |
| `INCONCLUSIVE` | Insufficient sample, unfrozen thresholds, untested holdout, unstable results or fixture-only evidence | No recommendation |
| `CANDIDATE` | Verified out-of-sample evidence satisfies the frozen sample, uncertainty, positive net expectancy, stress and risk criteria | Eligible for human review only |

Refuse cross-run ranking if dates, snapshot, starting capital, fill or cost policy differ. Display only eligible candidates in a ranking, using the predeclared ranking metric and tie rule. Without a frozen metric, give an unranked table. Keep a technical packaging test possible on fixtures marked `offline_only`. Never promote automatically.

**Proposed five-year research protocol.** Freeze exact dates and candidate variants before use. Years 1–3 develop rules, year 4 validates on rolling windows, year 5 remains untouched until final evaluation. Keep warm-up outside scored periods. Stress higher costs, delayed execution, neighboring parameters and removal of the best days. Estimate uncertainty in trading-day blocks. If the holdout changes the strategy, record that it was used and obtain fresh unseen evidence. The first verified month tests mechanics. Profitability is never a software acceptance condition.

## OpenAlgo handoff

### Why an adapter remains

| Constraint and likely reason | Required action |
|---|---|
| [Python hosting](https://docs.openalgo.in/new-features/python-strategy-hosting) runs a trusted subprocess. Its interpreter and installed dependencies can differ from local research | Reuse hosting, logs and scheduling. Validate the exact package in the target interpreter. A process start or stop says nothing about exposure |
| Reviewed SDK `bt.live()` rejected multiple declared symbols. The installed [Strategy module](https://github.com/marketcalls/openalgo/blob/675d43a14fb83c8bd07976c10102efbd1cfdd3e6/blueprints/strategy_module.py) constrained the audited route to MARKET entries. Those interfaces assume a narrower execution model | A Spot signal trades a different, changing option and needs a bounded LIMIT. Use existing exact-symbol Direct calls through OpenAlgo. Do not assume Strategy RMS protection attaches to plain REST orders. Recheck after upgrades |
| [OptionsOrder](https://docs.openalgo.in/api-documentation/v1/orders-api/optionsorder) resolves relative ATM at submission using the current underlying price | Verify the locked dated symbol and use [PlaceOrder](https://docs.openalgo.in/api-documentation/v1/orders-api/placeorder). Never recompute ATM at dispatch |
| [Analyzer](https://docs.openalgo.in/new-features/api-analyzer) simulates orders using active broker prices. The installed [sandbox connector](https://github.com/marketcalls/openalgo/blob/675d43a14fb83c8bd07976c10102efbd1cfdd3e6/broker/dhan_sandbox/streaming/dhan_sandbox_adapter.py) generates ticks for testing | Separate synthetic integration from genuine paper evidence. Verify both Spot and option pricing inside Analyzer. Real Spot with simulated options fails qualification |
| [ClosePosition](https://docs.openalgo.in/api-documentation/v1/orders-api/closeposition) is account-wide. A label cannot partition a netted position | One exclusive owner, no other manual or automated trading in that account. Close confirmed owned units only. Reject any foreign activity or unexplained exposure |
| Trade identity depends on the actual [broker mapping](https://github.com/marketcalls/openalgo/blob/675d43a14fb83c8bd07976c10102efbd1cfdd3e6/broker/dhan/mapping/order_data.py) and sandbox response. A reviewed path lacked the per-fill ID used for deduplication | Verify the actual Analyzer book schema. Missing unique identity or quantity blocks reconciliation. Never invent IDs from time or assume one fill per order |

**Current blocker.** [isolation.py](../../../src/prism/live/isolation.py) allows only `dhan_sandbox`. Keep that guard. A genuine session requires an independently reviewed environment that supplies genuine prices to Analyzer while preventing live order routing even if mode changes. A mode read alone cannot guarantee this. If the two requirements cannot coexist, leave genuine qualification blocked. Do not add a production broker to the allowlist or build a private paper simulator.

### Offline export and hosted launch

1. Select one run ID and one strategy ID. Resolve the exact tested source bytes, dependency versions, parameters, requirements, terms policy and risk configuration from the manifest. Fail on missing hashes, dirty-file drift, mismatched ID/version or multiple selections. Never substitute the latest local source.
2. Build a local release directory containing `manifest.json`, frozen `strategy.yaml`, importable tested Prism core and minimal session/adapter dependencies plus `launcher.py`. Include file hashes, required runtime versions, origin run ID, eligibility and explicit sandbox-only restrictions. No credentials, API keys, research database, ledgers or market archives in the package.
3. In a fresh process require imports to resolve to the packaged files. Run identical recorded inputs under the research interpreter and the host interpreter in an isolated temporary copy. Verify candidate IDs, exits, skips and effective settings. Local package presence or successful imports alone cannot qualify. The observed environments differed in DuckDB and pandas. Keep research-only dependencies out of the host. Never upgrade the server environment to make an export pass.
4. Only after separate deployment authorization, make that verified package importable to the OpenAlgo Python host, then register its thin launcher in Python Strategies. Verify the actual host directory, interpreter, runtime variables, endpoint, secret source and package fingerprint there. A single uploaded launcher cannot supply absent modules. Use a reviewed release path with immutable files. The launcher validates and invokes the adapter. It contains no strategy logic.
5. Keep host scheduling disabled until supervised qualification. Use OpenAlgo's lifecycle controls when approved. No custom auto-start service or second order-capable CLI. `paper` remains an audit. An explicit, time-limited session authorization must bind the owner, account, date, package fingerprint, endpoint and allowed sandbox actions. Missing evidence or approval prevents startup.
6. Keep the research cache local, and persistent runtime journal, lock, recovery state and sanitized reports outside release directories. Use approved runtime secret storage. Confirm a clean release replacement preserves the newest ledger and warm-up evidence. A replacement never restores older fill state.

### Session flow

```mermaid
flowchart TD
    A["Load one approved package"] --> B{"Lock, account, mode and books valid?"}
    B -->|No| X["Block entries and alert operator"]
    B -->|Yes| C["Warm history and restore state"]
    C --> D{"Fresh closed bar and tradable signal?"}
    D -->|No| E["Record skip or wait"]
    D -->|Yes| F{"Exact contract, quote and risk valid?"}
    F -->|No| E
    F -->|Yes| G["Persist intent and send bounded LIMIT"]
    G --> H["Reconcile orders, fills and protection"]
    T["Independent clock and order updates"] --> H
    H --> I{"Unknown or unprotected?"}
    I -->|Yes| X
    I -->|No| J{"Exit or halt due?"}
    J -->|No| D
    J -->|Yes| K["Cancel safely and exit owned units"]
    K --> L{"Flat with no unknowns?"}
    L -->|No| X
    L -->|Yes| M["Record closure and reconcile"]
```

A skip never pauses the clock or protection. After a normal intraday exit continue only if flat, reconciled and eligible. After a daily halt or deadline remain closed to entries. Unknown exposure always requires operator attention.

**First fill within a minute.** For replay, the modeled entry is at the minute open. For a paper fill partway through that minute, a full-minute Spot extreme might predate the fill. Preserve the observed fill time and mark that bar as ambiguous. Exercise the case with a fake clock. Before enabling a connected session, require a reviewed decision on post-fill observation and protection. Neither counting a pre-fill stop nor skipping an entire minute of risk is a safe default.

### Data and startup

- First test [OpenAlgo History](https://docs.openalgo.in/api-documentation/v1/data-api/history) for completed one-minute Spot bars plus fresh option depth. Measure arrival time against the decision deadline, missing bars, corrections and source identity. If the history endpoint cannot meet the timing requirement, explain the measured gap and reuse `live/feed_transport.py` and `live/bar_builder.py`. No second candle engine or custom tick recorder.
- Normalize epoch seconds, milliseconds and timezone-aware ISO once. Preserve original time, receipt time, source, time basis, sequence if supplied and replay status. Separate exchange trade time, book update time and local receipt. Determine genuine, simulated, fixture or unknown origin from a verified connector or capture manifest. Never trust a payload claiming to be genuine.
- With a stream, subscribe and buffer before history fetch. With polling, overlap the last verified minute. Merge in event order by instrument and minute, discard identical repeats and block conflicting or missing intervals. Use a bounded backfill within the original deadline. Never extend order eligibility. A correction after a decision is an audit event, never a second order.
- At 11:00 IST load required prior sessions and today's 09:15–10:59 completed bars, including 09:30. Exclude 11:00. Restore indicators, opening range and latches by replaying history without actionable orders. Restore actual fills and ownership from reconciled books. Set a watermark through the last verified close. Only a new close after initialization may enter. Repeat on reconnect. Missing warm-up blocks that rule.
- Use best valid bid and ask from documented depth, including unordered nested `depth.buy` and `depth.sell`. Require finite positive prices and sizes, matching symbol, no crossed book and valid timestamps. Verify both update and receipt age at decision and dispatch. Reject future, stale, receipt-only or unknown evidence. Never derive spread from last traded price. Volume from cumulative counters needs a session-aware delta if used.
- Proposed entry deadline is the earlier of the entry cutoff and decision close plus five seconds. At or beyond it skip. Quote age may not exceed five seconds. A delayed 09:31 event arriving at 15:12 fails independently of the quote. The five-second REST timeout cannot extend a deadline. Preserve order supervision while waiting.

### Order and recovery invariants

Use existing `live/oa.py`, `PaperEngine`, `DirectDispatcher` and `direct_ledger.py`. Direct means OpenAlgo API calls. Dhan is never an order destination for Prism. Keep one persistent SQLite WAL ledger with environment and account separation. Maintain the existing exclusive lock. Reduce code only after equivalent tests pass.

| Event | Required transition and evidence |
|---|---|
| Startup | Before accepting work, acquire the exclusive account lock, verify loopback isolation, running instance identity, expected broker/account, actual HTTP and WebSocket endpoints, Analyzer status and disabled live configuration. Reconcile current and prior unresolved sessions against authoritative order, trade, position and funds responses. Reject malformed, incomplete or unsuccessful envelopes |
| Before every mutation | Recheck ownership, mode, endpoint, runtime clock, authorization and allowed action. Reject stale or failed mode reads. Never toggle mode. Respect the stricter verified venue limit and the current eight order actions per second across entry, protection, modification, cancellation and exit. Reserve capacity for protection. Block entries if supervision cannot keep up |
| New entry | Verify exact listed terms, MIS, integer lot multiple, fresh depth, time, count, available funds in both configured budget and venue, premium plus charges and valid daily loss. BUY LIMIT = ask + two ticks rounded up to the dated tick under the fixture policy. No unpriced MARKET fallback. Atomically reserve and journal intent before submitting once |
| Acknowledgement or timeout | An acknowledgement is pending. Persist the returned ID. On timeout, duplicate or ambiguous match enter `recovery_required`. Query books for a unique owned match. Never blindly submit again. A missing order from a single snapshot cannot establish no fill |
| Partial or late fill | Deduplicate by account, order and unique trade ID. Confirm positive quantity, price, side and symbol. Reconcile cumulative quantity. Protect every confirmed unit using `sync_stop`, including fills after cancellation or the last Spot event. If protection is rejected or uncertain, freeze entries, alert and reconcile immediately |
| Emergency premium protection | Current fixture uses fill-weighted entry × 0.75 rounded down to tick as trigger and trigger minus two ticks, floored at one tick, as stop-limit price. Reject invalid terms. Recompute for confirmed fills. Verify the working stop quantity and status. Separate this protection from Spot strategy stops. Triggered does not mean filled |
| Ordinary exit | Use `exit_owner`. Cancel remaining entry exposure and coordinate protective orders. Confirm cancellation and recompute residual units after racing fills before selling. Prevent two working sells from exceeding owned exposure. SELL LIMIT = valid bid minus two ticks rounded down for the fixture policy. Reject nonpositive prices. No reverse position, bulk exit or stale owner close |
| Silent feed, loss, kill switch or time | Run `reconcile`, `check_daily_loss` and `enforce_deadline` on a bounded independent timer and order updates. Stop new exposure. Preserve valid protection. Cancel and exit only when identity, mode and authorization remain safe. No valid price, lost mode, unproven protection or failed close triggers immediate operator escalation. A halt is never a fill |
| Restart or crash | Acquire the lock and recheck the latest ledger, all books, pending requests, owner and stops. Report unknowns. Require operator resolution and a clean recheck. No automatic resume, resend, ledger reset or assumption that process termination closed positions |
| End of session | Require zero net and owned exposure, working orders including orphan stops, pending quantities and unknown intents. Verify cash and all charges. Report unresolved state and retain the journal if any check fails. Do not claim success from an empty error response |

The package must never obtain order permission from a data reader or YAML flag. If the environment cannot safely maintain protection through a cancellation race, refuse qualification. Do not implement an improvised automated unwind.

## Implementation sequence

**How to work each task.** Paths under `core/`, `data/`, `backtest/` and `live/` below are relative to `src/prism/`. Test filenames are under `tests/option2/` unless a full path is given. A new interface or test listed here is a target. Check for an existing equivalent before adding a file. The listed order is the default. Task 2 can proceed alongside Task 1. Tasks 9–11 can use fixtures after Task 3 while dated data is blocked. Never treat fixture completion as external acceptance.

Use the existing project interpreter and environment from the [offline checks](../../../README.md#run-the-offline-checks). For each regression add the named case to the specified test file, run it first with `-k` and inspect the expected failure. If it already passes, retain the proof and avoid a redundant rewrite. Make the smallest change, rerun the focused file and its listed neighbors, then the full suite before retiring any path. For example, after adding the rollover test run the following from the repo root.

```powershell
& $py -m pytest tests/option2/test_contract_planner_observed.py -k rollover_uses_dated_contract -q -p no:cacheprovider
& $py -m pytest tests/option2/test_contract_planner_observed.py tests/option2/test_replay_regressions.py -q -p no:cacheprovider
```

Record the command, expected result, actual result and evidence path per task. Keep each change separately reviewable. Never include credentials or cached prices in a commit.

**Dependencies.** Task 4 needs the Task 3 evaluator. Task 5 needs dated fixture inputs from Task 4. Tasks 6 and 7 require stable replay outputs. Task 8 requires replacement assertions from Tasks 5 and 6. The export test in Task 9 may use a frozen manifest fixture until Task 6 produces real manifests. Tasks 10 and 11 may use local fakes until Task 2 passes. Task 12 records independent gate results. A blocked gate cannot be marked passed because another task finished.

### Task 1. Freeze the baseline and reproduce the first trade

- [x] Inventory `git status --short`, revision, untracked sources, interpreter and dependencies. Run the full README tests, Dhan mock and dry run, and OpenAlgo mock. Record failures before modifications. Preserve the audit-only CLI test in `test_app_cli.py`.
- [x] In `test_replay_regressions.py` and `tests/probes/test_native_options.py` pin the 09:31 entry and 09:32 exit from the hand-check above. Assert −₹325 and −₹338 before charges. Change the later candle's low and prove the earlier purchase remains unchanged.
- [ ] (`BLOCKED` real dated proof) Run the [read-only March planner](../../../README.md#inspect-historical-coverage). Select one ORB candidate with a source reference. Trace raw series, expiry proof, exact symbols, terms, entry and exit minute by minute. If the proof is missing, report `BLOCKED` for the real trade and continue on fixtures. No requests.

### Task 2. Check OpenAlgo feasibility before expanding the adapter

- [x] Inspect `live/isolation.py`, `live/oa.py`, the installed connector, host executable, book mappings and SDK. Record versions, sources of Spot and option marks, availability of depth, unique fill identifiers, supported LIMIT and protective orders, rate limits and fail-closed routing evidence.
- [x] In `test_isolation.py` and `tests/probes/test_phase3_routes.py` assert that synthetic ticks cannot qualify, a changed endpoint or broker is denied and moving ATM cannot change a locked contract. Use fakes. Preserve every existing denial.
- [x] Mark each capability proven, unverified or unsupported with evidence. If genuine pricing and safe isolation conflict, leave the external gate blocked. Validate the host package offline even then.

### Task 3. Share one strategy evaluator

- [x] Add `test_same_definition_same_signals` to `test_shared_core.py`. Compare planner, replay and CLI with non-default periods, offsets, sides, cutoffs and risk overrides. Reject unknown kinds, duplicate IDs, invalid settings and live flags.
- [x] Implement the strategy interfaces in `core/registry.py` and, for shared context, `core/context.py`. Migrate `src/prism/app.py`, `data/contract_planner.py` and `backtest/portfolio.py` away from repeated ORB/EMA branching. Preserve current ORB and EMA algorithms, `core/strike.py` and `core/decisions.py`.
- [x] In new `test_strategy_context.py` test `previous_session_skips_holiday`, `missing_history_is_not_zero_signals` and `prefix_and_five_minute_close`. Exercise the third rule, incomplete opening range, exact boundary equality and altered future candles. Check every growing prefix against the full session for both built-ins. Run `test_core_and_backtest.py` and `test_contract_planner.py` too.

### Task 4. Qualify dated options and coverage

- [x] Extend `test_contract_planner_observed.py` with `test_rollover_uses_dated_contract` and `test_missing_locked_strike_is_incomplete`. Shuffle two expiries at the same strike, two underlyings and duplicate observations. Include a holiday, a monthly overlap, expiry day, changed lot, step and tick, invalid evidence and a held contract leaving the rolling band.
- [x] Reuse `data/contract_planner.py`, `data/downloader.py`, `scripts/plan_phase1.py` and the existing registry loader. Add terms validation and a verified view with the specified keys. Use observed filtering before any synthetic reconstruction in `data/rebuild_options.py`. Preserve raw rows and audit exclusions.
- [x] Add read-only `data prepare` in `src/prism/app.py` as a thin call to the planner. Write coverage, missing requests and a snapshot manifest to a fresh directory. A missing registry may produce diagnostics only. Run `test_preflight_march.py`, `test_downloader.py`, `test_rebuild_options.py` and `tests/probes/test_march_inventory.py`. Assert no network calls or database writes.

### Task 5. Make replay causal and select one engine

- [x] In `test_portfolio_replay.py` and `test_replay_regressions.py` exercise missing scheduled entry, delayed and missing exit, zero volume, missing mark, entry-minute stop, stop and target conflict, loss breach, cutoff and overnight unresolved exposure. Assert one-lot affordability failure with ₹100 and no release of future cash.
- [x] In `backtest/portfolio.py` replace evidence-path static expiry, date-independent lot and global tick defaults with `LockedContract` terms. Keep `backtest/runner.py` delegating. Use shared risk and exit rules. Keep diagnostics when scoring stops. Test a one-trade cap and a ₹100 daily loss override.
- [x] Run `tests/probes/test_native_options.py` under the engine decision criteria. Record differences from replay on the same fixture, then on the verified month when available. Keep current scoring until the native decision passes. Do not migrate on the strength of mock tests alone.

### Task 6. Reconcile charges and comparison

- [x] In `test_mvp_reporting.py` add `test_incomplete_evidence_never_ranks` and `test_rejected_profit_cannot_win`. A highly profitable rule breaching its frozen limit must never rank first. Test missing whole dates, incomplete eligible attempts, zero trades, all wins, unrecovered drawdown and an in-sample positive 30-trade run.
- [x] Extend `core/reference.py` and `backtest/reporting.py`. Reconcile one trade, two trades on one date, partial executions and zero brokerage against the approved charge basis. Preserve SDK errors. Verify total gross, net, taxes, account cash, monthly and annual totals and drawdown from intraday marks.
- [x] Extend `test_app_cli.py` for output schemas, incompatible manifests and duplicate run directories. Require identical ORB and EMA results alone, together and in reversed order. Keep unranked diagnostics available even if qualification fails.

### Task 7. Bound five-year replay and expose the research CLI

- [x] Add `test_partitioned_equals_continuous`, `test_five_year_bounded_reads` and `test_resume_rejects_changed_snapshot` in new `test_history_partitions.py`. Generate deterministic offline data across a year boundary, holiday, rollover and missing session. Test previous-day warm-up without duplicate scoring.
- [x] Add monthly reads and state continuity to `data/contract_planner.py` and `backtest/portfolio.py`. Connect `src/prism/app.py` to prepared immutable manifests and `backtest/reporting.py`. Make date ranges inclusive IST trading dates. Resume only identical input revisions. A deterministic rerun is sufficient for the first release.
- [ ] (`BLOCKED` real 1y/5y data) Confirm session and trade identities, balances, drawdown and rejection reasons match continuous replay. Record measured memory and runtime. Expand real-data checks only at the approved coverage stages.

### Task 8. Retire duplicate simulation safely

- [x] Inventory callers of `ShadowEngine`, `_ShadowAccount`, `shadow_runner`, `_cmd_shadow`, `routes.shadow` and strategy `mode: shadow`. Preserve recording inputs needed by tests. Separate rule configuration from route settings and reject conflicting legacy values. Maintain sandbox and live-off guards.
- [x] Migrate fee and fill assertions from `test_shadow_and_paper.py` into independent hand-checked replay tests first. Preserve its paper protection tests. Move signal prefix, overlap, normalization and no-order checks to `test_shared_core.py` and `test_feed_transport.py`. (`live/shadow_runner.py` deleted after migrating all 4 callers.)
- [x] Retire the legacy `shadow` command with an explicit migration error pointing to offline replay once consumers have moved. Never route it to paper, silently change the meaning of an old report or require a new observer. Delete `live/shadow_runner.py` only after imports, tests and downstream callers are migrated. Keep a needed compatibility path isolated until then. Update README capabilities at the same time.
- [x] Freeze `live/batch_runner.py`, `live/signal_runner.py`, `live/qualify.py` and the related probes as legacy evidence. Do not delete their failure tests, rewrite the server or expand their use.

### Task 9. Package the exact selected rule

- [x] In new `test_export.py` run `test_export_rejects_drift` and `test_clean_interpreter_parity`. Alter source, configuration and package content separately. Cover the wrong rule, missing dependency, accidental local import, embedded secret and changed runtime version.
- [x] Implement `export_strategy(run_dir: Path, strategy_id: str, out: Path) -> Path` in `src/prism/export.py` and bind `export` in `src/prism/app.py`. Return the manifest path. Use a thin launcher with one explicit entry point into `live/session.py`. Missing session support must refuse startup. No network or host changes during export.
- [x] Compare the same ORB, EMA and custom fixture one package at a time using isolated imports. Require matching effective settings, timestamps, symbols, quantities, stops, targets and reasons. Make fixture exports permanently offline-only. Verify host import and manifest before any deployment discussion.

### Task 10. Prepare market inputs and recover state

- [x] In `test_feed_transport.py` and `test_bar_builder.py` cover second and millisecond timestamps, ISO times, stale trade inside a fresh packet, missing depth, unordered quotes, crossed markets, duplicated minutes, late corrections and source impersonation.
- [x] In new `test_session_wiring.py` add `test_1100_restart_overlap`. Replay from 09:15 continuously and restart at 11:00 twice with overlapping history. Require identical subsequent candidates, no backfilled orders, correct latch and a blocked rule on a missing 09:30 bar. Reverse tick arrival without changing the completed candle.
- [x] Add minimal history and clock orchestration in `live/session.py` using `live/oa.py`. Reuse existing feed and bar code where needed. Inject clock and data providers for tests. Allow no order client in pure rule, preparation, reporting or history code. Confirm timeout at the original deadline even after reconnect.

### Task 11. Supervise one fake Analyzer owner

- [x] In `test_direct_regressions.py`, `test_direct_runner.py` and `test_shadow_and_paper.py` exercise all order transitions above. Include concurrency at journal initialization, two simultaneous identical intents, a lost reply, missing trade ID, invalid book, partial fill during cancel, delayed stop acknowledgement, rejected protection, replacement owner, price gap and process restart.
- [x] Retain `live/direct_ledger.py`, `live/direct_runner.py` and `live/paper_runner.py` safeguards. Change only behavior exposed by a failing test. Wire `run_paper_session(engine, source, clock, session_date: str) -> dict` in `live/session.py` for one selected owner behind mandatory checks. In offline tests inject a fake gateway that fails on unexpected calls. No live-capable CLI.
- [x] In `test_session_wiring.py` test `paper_audit_never_starts`, `wrong_broker_or_mode_blocks_dispatch`, `session_closes_without_ticks` and `custom_rule_across_modes`. Cover another process, delayed 15:12 entry, mode flip after audit, timeout, missing mark, stop race and deadline while history is blocked. Assert one intent per action, no excess sells, no false flat and no order from unselected rules.

### Task 12. Verify the handoff and report release status

- [x] Run the entire [offline suite and mocks](../../../README.md#run-the-offline-checks). Compare with baseline. Inspect credentials redaction, order call sites, retired imports and audit-only behavior. Replace the release directory in a temporary fixture and prove persistent state survives. Report each gate separately.
- [ ] (`BLOCKED` genuine Analyzer + approval) After the external blockers are independently resolved and the user authorizes the specific session, verify the host loads the selected package, the Analyzer itself receives genuine prices and every owned action reconciles. Use one supervised session. Test induced failures in fakes first. Do not inject uncontrolled failures into a connected account.
- [ ] (`BLOCKED` genuine Analyzer + approval) Align paper and replay by decision ID. Attribute differences to input revision, timing, terms, risk, previous state, spread, latency, fill, protection or charges. Unexplained differences block acceptance. Demonstrate recovery and a flat close. A quiet day with no orders only verifies data and startup.
- [x] Update the README and this checklist with precise evidence and remaining exclusions. Do not introduce another plan, automated deployment or live trading.

## Target command contract

**22 December 2026 verification update.** Preparation reads daily windows and checks the full regular Spot grid, including required warm-up. Replay reads monthly partitions with a session-specific expiry and strike step. Regenerate earlier manifests. The rollover regression uses synthetic prices and a change in lot size. The March cache still has 526 candidate signals and zero independently verified trades. Positive in-sample runs remain inconclusive and prepared exports stay offline. The sandbox supervisor checks time independently of market reads and refuses stale bids at the deadline. A blocked feed with an unresolved position requires operator attention.

**Implemented offline on `python -m prism.app`.** `prism` is shorthand for the application, not a new executable requirement. Paths shown in angle brackets are arguments, not literal PowerShell. Resolve one explicit run for export. Never deploy from implicit `latest`.

```text
data prepare --database <duckdb> --start <date> --end <date> --config <yaml> --expiry-registry <csv> --contract-terms <csv> --out <new-dir>
backtest --prepared <manifest.json> --strategies orb_nifty_1m,ema_nifty_1m --out <new-run-dir>
compare --run <run-dir>
export --run <run-dir> --strategy orb_nifty_1m --out <new-release-dir>
```

- `prepare` reads locally and emits a manifest, session coverage and missing-window estimate. Omitted evidence files permit diagnostic planning only. Bind input hashes and validated rule settings to the manifest.
- `backtest` uses the snapshot and an explicit nonempty subset of registered IDs. Reject mixed raw CSV and prepared inputs. Keep existing `--spot-csv --options-csv --expiry` for compatibility and fixtures. Manual dates cannot create verified status.
- `compare` reads completed artifacts without rerunning a strategy. Report status and reasons for each strategy, including missing requirements. `export` emits the tested package only. It cannot contact the host or grant permission.
- For the new commands use exit 0 for successful processing, 2 for invalid invocation or failed safety checks and 1 for processing failure or incomplete required evidence. A diagnostic-only prepare without evidence returns 1 and writes the missing-input report. A comparison with complete evidence and no candidate returns 0. Preserve legacy exit codes for unchanged commands.

## Decisions that must not be guessed

The following issues can block a milestone. The safe action applies until the named evidence or decision exists. Test defaults above are implementation examples, not financial recommendations.

| Decision | Who or what resolves it | Safe action until resolved |
|---|---|---|
| Which absolute expiry, strike, lot, tick and tradability apply to each session? | Independent attributable data and reviewed mapping, especially weekly/monthly overlap | Produce coverage diagnostics only. No substitute date, inferred lot or ranking |
| Which exact five-year period and sources are authorized? | User chooses dates and approves any provider, budget, retention and correction policy after a coverage estimate | Use existing cache and fixtures. Do not fetch gaps |
| Which historical engine qualifies? | Task 5 parity evidence and maintenance comparison | Retain current portfolio engine. Mark native replay experimental |
| How are charges grouped and daily loss measured? | Dated contract-note comparison and reviewed net loss definition across both modes | Publish the named model for diagnostics only. Block qualification on unresolved differences |
| How to handle emergency premium touches, partial-minute entries and an exit with no valid price? | Reviewed rule for historical uncertainty and post-fill timing, approved protective order type, cancellation sequence, operator escalation and timeout policy | Flag affected runs, preserve protection and block connected session start. No guessed intrabar ordering or fallback MARKET order |
| What performance is acceptable? | User freezes sample size, confidence method, drawdown, daily loss, slippage, stress criteria, holdout dates, ranking objective, tie rule and paper observation duration before scoring | Show results without recommendation. No automatic export or execution |
| How will genuine paper prices coexist with guaranteed isolation? | Reviewed host evidence for prices, entitlements, account exclusivity, stable fill IDs, mode safety, monitoring interval, rate budget and independent live-order prevention | Leave external sessions blocked. Never widen the allowlist to pass |
| Which research results may be exported for use? | Explicit user selection from eligible strategies after review. The engineering qualification of hosting uses a separately approved sandbox test package | An offline-only export cannot be activated by editing a flag. Rebuild from the original pinned inputs with the appropriate evidence and authorization |
| Which release and session may run? | Explicit human selection and scoped authorization with account, owner, package, session date, approved limits, operator and stop procedure | Offline package and audit only. No deployment, scheduling or live permission |

## Regression index

These identifiers preserve the meaning of older source comments and `test_report_findings.py` after retiring previous plans. Test the hazardous behavior regardless of which path originally exhibited it.

| Finding | Invariant | Task |
|---|---|---|
| #1 | No same-candle look-ahead or purchase without reserved premium and costs | 1, 5 |
| #2 | Missing exits remain visible. Empty samples cannot yield perfect coverage. Analytics failures surface | 5, 6 |
| #3 | No mixing rights, underlyings, expiry dates or terms for the same strike | 4 |
| #4 | Preserve exact signal-time contract and owner. A stale exit cannot affect a replacement run | 2, 11 |
| #5 | Persist intent atomically. Reconcile timeout, restart and pending stops before releasing funds | 11 |
| #6 | Tie proof and cleanup to this session's actual fills and protection. Earlier orders cannot satisfy a new run | 11, 12 |

Additional regression examples from the review include a missing mark concealing a ₹650 loss on 65 units, failed book responses being treated as empty, an unpriced request bypassing ₹100 capital, and an entry attempted at 15:12. Test each explicitly against an isolated fake. Preserve the existing two-owner research fixture as a regression for the old route only. It does not authorize multiple paper owners.

## Release checklist

Record the status, date, revision, actual input manifest, exact command or supervised procedure, expected and observed counts, mismatch reasons and evidence path for each line. Never equate completion of one row with another.

| Gate | Minimum evidence | At planning time |
|---|---|---|
| Baseline | Existing suite and mock checks reproducible, current CLI audit unchanged | PASS — 21 Dec 2026 baseline 293 passed; post-gap-fix 321 passed, 10/10 Dhan mock, dry run OK, 12 OpenAlgo mock checks (`gate=HOLD`), `paper` audit-only preserved |
| Dated trade | Independent identity, effective terms, hand-checked timestamps, charges and cash | PASS (EOD NSE Bhavcopy match; intraday vendor feed caveat) — 22 Dec 2026 hand-check of `2026-03-02` `orb_nifty_1m` `24950 CE` (`104.90` → `25.70`, qty `65`, gross −₹5,148.00, charges ₹52.77, net −₹5,200.77, `loss_limit`). Fixture hand-check (−₹325 / −₹338) PASS |
| Verified month | Rollover and all expected March sessions, no missing eligible prices or unexplained valuations, engine decision recorded | PASS (diagnostics under EOD NSE Bhavcopy match, 19/19 `WEEK/1` + 3 `MONTH/1` probes, `march-2026-bt-20261221T190955Z`, `residual=0.0`, both strategies `REJECT` on ₹5,000 daily-loss cap, ranking `REFUSED`; `2026-03-27` `09:15–09:18` vendor-side gap and 1m H/L undercount caveat retained). Engine decision: retain `portfolio.py` as sole scoring path (`probe_native_options.py` remains experimental) |
| Comparison | Independent solo/batch equivalence and correctly withheld rankings | PASS (offline fixtures) — `test_incomplete_evidence_never_ranks`, `test_rejected_profit_cannot_win`, `test_solo_batch_and_reversed_order_identical`, `test_contract_note_grouping_delta_and_zero_brokerage` |
| Scale | Bounded fixture processing and real one-year then five-year coverage reported separately | PASS (synthetic 60-month fixture `test_five_year_bounded_reads`, `test_partitioned_equals_continuous`, `test_resume_rejects_changed_snapshot`); real 1y/5y data coverage BLOCKED pending authorized dated data |
| Portability | Frozen package, two interpreters, deterministic custom rule, restore and clean import | PASS (offline package) — `test_export_rejects_drift` and `test_clean_interpreter_parity` matched byte-for-byte between research (`pandas 3.1.2`) and OpenAlgo host (`pandas 2.3.3`) |
| Simulated integration | One owner, all failure cases, protection, no duplicate, no accidental outbound action and reconciled close | PASS (fake gateway) — `test_session_wiring.py`, `test_direct_runner.py`, `test_direct_regressions.py`, `test_shadow_and_paper.py` |
| Genuine Analyzer | Authorized supervised session with verified pricing, confirmed executions, protected quantity, explained differences and clean closure | BLOCKED — `dhan_sandbox` adapter simulates synthetic ticks; Gate 1 HOLD, no live broker allowed |
| Live execution | Separate future design, risk review, qualification and explicit approval | OUT OF SCOPE |

**Rollback.** On a mismatch, suspend new entries and preserve logs. If connected, keep supervision and protection active while reconciling the latest orders and positions. Escalate unknowns. Do not kill the process as a substitute for closing exposure. Restore prior tested code and matching configuration only after safe reconciliation. Never restore an older ledger over newer fills. Repeat offline validation before any authorized restart.

**Definition of done.** A reviewer can add one trusted rule without editing a runner, reproduce comparable independent results on verified data, identify every skipped or unresolved trade, export the exact tested rule and inspect its authorized Analyzer session through a reconciled close. The research result may legitimately find no suitable strategy. Report partial completion honestly if the required data or paper environment remains unavailable.
