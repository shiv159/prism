"""Multi-session, multi-strategy causal portfolio replay with next-open fill parity.

Key invariants (see docs/superpowers/plans/2026-12-21-option-b-lite.md, historical replay):
- Entries and queued exits execute strictly at the NEXT observed REAL non-zero-volume
  bar's open with adverse slippage.
- Opening buys at bar `t` only see cash available BEFORE bar `t` (no future-close funding).
- Completed bar `t` is evaluated for stops/targets/scheduled exits AFTER opening fills,
  including on the entry minute itself. Stop takes priority over target.
- Synthetic (`B76_SYNTH` / `estimated=True`) and zero-volume bars are never filled.
- Unresolved exposure persists across sessions (never silently reset or dropped).
- `run_independent_backtests` gives each strategy its own isolated capital pool so solo
  and parallel results are identical.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal
from typing import Literal, Protocol

import pandas as pd

from prism.core.context import build_session_context, compute_decision_id
from prism.backtest.fills import option_fill_price
from prism.core.reference import (
    compare_contract_note_grouping,
    option_entry_cost,
    option_round_trip_cost_breakdown,
    strategy_brokerage,
)
from prism.core.decisions import (
    entry_block, option_bar_error, ts_to_ist_time,
    MAX_ENTRY_UNTIL,
    MINUTE_SECONDS,
    ExitTrigger,
    LockedContract,
    SpotSignal,
    evaluate_exit_trigger,
    is_entry_window_open,
    parse_hhmm,
    ts_to_ist_date,
    validate_cutoffs,
)
from prism.core.ema import evaluate_ema_crossover
from prism.core.orb import evaluate_orb
from prism.core.registry import StrategyDefinition, can_enter

_TICK_SIZE = 0.05


class StrategySpec(Protocol):
    name: str
    underlying: str
    expiry: str
    lots: int
    lot_size: int
    exit_at: str
    square_off_cutoff: str

    def evaluate_session(self, session_spot: pd.DataFrame) -> list[SpotSignal]:
        ...


@dataclass(frozen=True)
class OrbStrategy:
    name: str
    underlying: str
    expiry: str
    lots: int = 1
    lot_size: int = 65
    range_minutes: int = 15
    rr: float = 2.0
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH"
    entry_until: str = "15:00"
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    step: int = 50
    strike_offset: int = 0
    version: str = "1.0"
    max_daily_loss: float = 5000.0
    max_trades_per_day: int = 2
    brokerage_per_order: float = 20
    option_sl_pct: Decimal = Decimal("0.20")
    option_target_pct: Decimal = Decimal("0.40")
    overall_sl_mtm: Decimal = Decimal("2400")
    fee_reserve: Decimal = Decimal("100")
    slippage_reserve: Decimal = Decimal("0")

    def evaluate_session(self, session_spot: pd.DataFrame) -> list[SpotSignal]:
        return evaluate_orb(
            session_spot,
            range_minutes=self.range_minutes,
            rr=self.rr,
            exit_at=self.exit_at,
            square_off_cutoff=self.square_off_cutoff,
            latch=None,
            step=self.step,
            strike_offset=self.strike_offset,
            side_filter=self.side_filter,
        )


@dataclass(frozen=True)
class EmaBreakoutStrategy:
    name: str
    underlying: str
    expiry: str
    fast: int = 5
    slow: int = 15
    lots: int = 1
    lot_size: int = 65
    rr: float = 2.0
    stop_pct: float = 0.002
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH"
    entry_until: str = "15:00"
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    step: int = 50
    strike_offset: int = 0
    version: str = "1.0"
    max_daily_loss: float = 5000.0
    max_trades_per_day: int = 2
    brokerage_per_order: float = 20
    option_sl_pct: Decimal = Decimal("0.20")
    option_target_pct: Decimal = Decimal("0.40")
    overall_sl_mtm: Decimal = Decimal("2400")
    fee_reserve: Decimal = Decimal("100")
    slippage_reserve: Decimal = Decimal("0")

    def evaluate_session(self, session_spot: pd.DataFrame) -> list[SpotSignal]:
        return evaluate_ema_crossover(
            session_spot,
            fast=self.fast,
            slow=self.slow,
            rr=self.rr,
            stop_pct=self.stop_pct,
            exit_at=self.exit_at,
            square_off_cutoff=self.square_off_cutoff,
            step=self.step,
            strike_offset=self.strike_offset,
            side_filter=self.side_filter,
        )


@dataclass(frozen=True)
class PortfolioSummary:
    all_trades: list[dict]
    trades_by_strategy: dict[str, list[dict]]
    real_coverage_pct: float | None
    low_coverage: bool
    sessions_processed: int
    opening_wealth: float
    closing_wealth: float
    net_pnl: float
    performance: object | None
    rejected_signals: list[dict] = field(default_factory=list)
    unresolved_positions: list[dict] = field(default_factory=list)
    session_incomplete: bool = False
    data_quality: dict = field(default_factory=dict)
    decisions: list[dict] = field(default_factory=list)
    daily_reconciliation: list[dict] = field(default_factory=list)
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    equity_rows: list[dict] = field(default_factory=list)
    run_id: str = ""


def _index_options(options_1m: pd.DataFrame) -> dict[tuple[int, str, str, float, str], dict]:
    """Key option bars strictly by full dated contract identity."""
    lookup: dict[tuple[int, str, str, float, str], dict] = {}
    if options_1m.empty:
        return lookup
    required = {"ts", "underlying", "expiry", "strike", "opt_type"}
    missing = required - set(options_1m.columns)
    if missing:
        raise ValueError(f"options_1m missing dated contract columns: {sorted(missing)}")
    for _, row in options_1m.iterrows():
        key = (
            int(row["ts"]),
            str(row["underlying"]).upper(),
            str(row["expiry"]),
            float(row["strike"]),
            str(row["opt_type"]).upper(),
        )
        if key in lookup:
            raise ValueError(f"Duplicate option bar detected for key={key}")
        lookup[key] = row.to_dict()
    return lookup


def _strategy_entry_until(s: StrategySpec) -> time:
    raw = getattr(s, "entry_until", None)
    if raw is None:
        return min(MAX_ENTRY_UNTIL, parse_hhmm(s.exit_at, "exit_at"))
    t_entry = parse_hhmm(str(raw), "entry_until")
    t_exit = parse_hhmm(s.exit_at, "exit_at")
    return min(t_entry, t_exit, MAX_ENTRY_UNTIL)


def _strategy_version(s: StrategySpec) -> str:
    return str(getattr(s, "version", "1.0"))


def _strategy_decision_id(s: StrategySpec, day_iso: str, bar_ts: int, direction: int) -> str:
    cfg_fp = str(getattr(s, "config_fingerprint", "") or f"{s.name}:{_strategy_version(s)}")
    return compute_decision_id(
        session_date=day_iso,
        strategy_id=s.name,
        strategy_version=_strategy_version(s),
        config_fingerprint=cfg_fp,
        underlying=s.underlying,
        bar_ts=bar_ts,
        direction=direction,
    )


def _as_strategy_def(s: StrategySpec) -> StrategyDefinition:
    if hasattr(s, "resolved") and hasattr(s.resolved, "definition"):
        return s.resolved.definition
    return StrategyDefinition(
        id=str(s.name),
        version=str(getattr(s, "version", "1.0")),
        kind="orb",
        underlying=str(s.underlying),
        lots=int(s.lots),
        lot_size=int(s.lot_size),
        exit_at=str(s.exit_at),
        square_off_cutoff=str(s.square_off_cutoff),
        max_daily_loss=float(getattr(s, "max_daily_loss", 5000.0)),
        max_trades_per_day=int(getattr(s, "max_trades_per_day", 2)),
        option_sl_pct=Decimal(str(getattr(s, "option_sl_pct", "0.20"))),
        option_target_pct=Decimal(str(getattr(s, "option_target_pct", "0.40"))),
        overall_sl_mtm=Decimal(str(getattr(s, "overall_sl_mtm", "2400"))),
        fee_reserve=Decimal(str(getattr(s, "fee_reserve", "100"))),
        slippage_reserve=Decimal(str(getattr(s, "slippage_reserve", "0"))),
    )


def _eval_premium_exit(
    pos: dict,
    obar: dict,
    strategy: StrategySpec,
    *,
    bar_ts: int,
    fill_priority: Literal["stop_first", "target_first"],
) -> tuple[str, Decimal, bool] | None:
    """Evaluate gap-first then intrabar premium SL / overall MTM SL / target exits."""
    entry_px = Decimal(str(pos["entry_price"]))
    qty = Decimal(str(pos["qty"]))
    sl_pct = Decimal(str(getattr(strategy, "option_sl_pct", "0.20")))
    tgt_pct = Decimal(str(getattr(strategy, "option_target_pct", "0.40")))
    mtm_cap = Decimal(str(getattr(strategy, "overall_sl_mtm", "2400")))

    pct_stop = entry_px * (Decimal("1") - sl_pct)
    mtm_stop = entry_px - (mtm_cap / qty)
    if mtm_stop > pct_stop:
        stop_px = mtm_stop
        stop_reason = "overall_sl_mtm"
    else:
        stop_px = pct_stop
        stop_reason = "premium_stop"
    target_px = entry_px * (Decimal("1") + tgt_pct)

    bar_o = Decimal(str(obar["open"]))
    bar_h = Decimal(str(obar["high"]))
    bar_l = Decimal(str(obar["low"]))

    # Opening gaps processed strictly BEFORE intrabar touches (skip on entry bar itself).
    if bar_ts > int(pos["entry_ts"]):
        if bar_o <= stop_px:
            return stop_reason, bar_o, False
        if bar_o >= target_px:
            return "premium_target", bar_o, False

    hit_stop = bar_l <= stop_px
    hit_target = bar_h >= target_px
    if hit_stop and hit_target:
        if fill_priority == "target_first":
            return "premium_target", target_px, True
        return stop_reason, stop_px, True
    if hit_stop:
        return stop_reason, stop_px, False
    if hit_target:
        return "premium_target", target_px, False
    return None


def run_portfolio_backtest(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    strategies: list[StrategySpec],
    *,
    capital: float,
    slippage_ticks: int = 2,
    lot_sizes_by_date: dict[str, int] | None = None,
    run_id: str = "",
    initial_peak: float | None = None,
    prior_spot_history: pd.DataFrame | None = None,
    session_terms: dict[str, tuple[str, int]] | None = None,
    session_grids: dict[str, range] | None = None,
    exit_mode: Literal["premium", "spot", "dual"] = "premium",
    fill_priority: Literal["stop_first", "target_first"] = "stop_first",
    entry_delay: int = 0,
) -> PortfolioSummary:
    """Replay one or more strategies across IST sessions with causal next-open fills."""
    from prism.backtest.runner import _trades_to_metrics_frame, metrics
    from prism.core.decisions import validate_entry_delay

    entry_delay = validate_entry_delay(entry_delay)
    if capital <= 0:
        raise ValueError("capital must be positive")
    if not strategies:
        raise ValueError("Provide at least one strategy")
    if exit_mode not in ("premium", "spot", "dual"):
        raise ValueError(f"Unsupported exit_mode: {exit_mode!r}")
    if fill_priority not in ("stop_first", "target_first"):
        raise ValueError(f"Unsupported fill_priority: {fill_priority!r}")
    names = [s.name for s in strategies]
    if len(names) != len(set(names)):
        raise ValueError("Strategy names must be unique within a portfolio")
    for s in strategies:
        validate_cutoffs(s.exit_at, s.square_off_cutoff)

    slippage = float(slippage_ticks) * _TICK_SIZE
    opt_map = _index_options(options_1m)
    free_cash = float(capital)

    all_trades: list[dict] = []
    trades_by_strategy: dict[str, list[dict]] = {s.name: [] for s in strategies}
    rejected_signals: list[dict] = []
    unresolved_positions: list[dict] = []
    decisions: list[dict] = []
    daily_reconciliation: list[dict] = []
    equity_points: list[tuple[pd.Timestamp, float]] = []
    equity_curve: list[tuple[int, float]] = []
    equity_rows: list[dict] = []
    running_peak = float(capital if initial_peak is None else max(initial_peak, capital))

    open_pos: dict[str, dict | None] = {s.name: None for s in strategies}
    carried_unresolved: dict[str, bool] = {s.name: False for s in strategies}
    unresolved_recorded: set[str] = set()

    candidates_count = 0
    eligible_attempts = 0
    priceable_entries = 0
    missed_entries = 0
    delayed_exits = 0
    zero_volume_skipped = 0
    synthetic_exclusions = 0
    missing_marks = 0
    ambiguity_count = 0

    if spot_1m.empty:
        dq = {
            "candidates": 0,
            "eligible_attempts": 0,
            "priceable_entries": 0,
            "missed_entries": 0,
            "rejected_signals": 0,
            "filled_trades": 0,
            "delayed_exits": 0,
            "zero_volume_skipped": 0,
            "synthetic_exclusions": 0,
            "ambiguity_count": 0,
            "unresolved_count": 0,
            "real_closed_coverage_pct": None,
            "entry_coverage_pct": None,
        }
        return PortfolioSummary(
            all_trades=[],
            trades_by_strategy=trades_by_strategy,
            real_coverage_pct=None,
            low_coverage=False,
            sessions_processed=0,
            opening_wealth=float(capital),
            closing_wealth=float(capital),
            net_pnl=0.0,
            performance=None,
            data_quality=dq,
            run_id=run_id,
        )

    spot_work = spot_1m.sort_values("ts", kind="mergesort").copy()
    spot_work["_ist_date"] = [ts_to_ist_date(int(t)) for t in spot_work["ts"]]
    sessions = list(spot_work.groupby("_ist_date", sort=True))

    gaps = 0
    base_strategies = strategies
    for day_iso, day_df in sessions:
        session_grid = None
        if session_terms is not None:
            from dataclasses import replace
            from prism.core.registry import build_strategy_instance

            from prism.core.research_calendar import session_overrides

            expiry, step = session_terms[day_iso]
            overrides = session_overrides(day_iso) if session_grids is not None else {}
            if overrides:
                session_grid = session_grids[day_iso]
            strategies = [
                build_strategy_instance(replace(s.resolved.definition, strike_step=step, **overrides),
                                        expiry, s.brokerage_per_order,
                                        config_fingerprint=s.config_fingerprint, session_grid=session_grid)
                for s in base_strategies
            ]
        gaps_before, misses_before = gaps, missed_entries
        gaps += int(day_df["ts"].diff().dropna().ne(60).sum())
        counts = {s.name: 0 for s in strategies}
        realized = {s.name: 0.0 for s in strategies}
        halted = set()
        session_spot = day_df.drop(columns=["_ist_date"]).reset_index(drop=True)
        day_opening_cash = free_cash
        day_gross = 0.0
        day_charges = 0.0
        day_net = 0.0
        day_trades = 0
        day_trade_tuples: list[tuple[float, float, int]] = []

        # Collect prior sessions up to (strictly before) day_iso for prior-history rules.
        sig_maps: dict[str, dict[int, SpotSignal]] = {}
        for s in strategies:
            reqs = getattr(s, "requirements", None)
            if (
                reqs is not None
                and hasattr(s, "evaluate_context")
            ):
                prior_chunks = [
                    d_df.drop(columns=["_ist_date"])
                    for p_day, d_df in sessions
                    if reqs.prior_trading_sessions and p_day < day_iso
                ]
                if prior_spot_history is not None and not prior_spot_history.empty:
                    prior_chunks.insert(0, prior_spot_history)
                prior_chunks.append(session_spot)
                combined_hist = pd.concat(prior_chunks, ignore_index=True)
                as_of = int(session_spot["ts"].max()) + MINUTE_SECONDS
                ctx = build_session_context(
                    combined_hist,
                    day_iso,
                    as_of_ts=as_of,
                    prior_trading_sessions=int(reqs.prior_trading_sessions),
                    strike_step=int(getattr(s, "step", 50)),
                )
                result = s.evaluate_context(ctx)
                if not result.ready:
                    gaps += 1
                    rejected_signals.append(dict(strategy=s.name, session_date=day_iso, reason=result.reason))
                sigs = result.signal_list
            else:
                sigs = s.evaluate_session(session_spot)
            candidates_count += len(sigs)
            sig_maps[s.name] = {sig.ts: sig for sig in sigs}

        cutoffs = {
            s.name: validate_cutoffs(s.exit_at, s.square_off_cutoff, session_grid=session_grid)
            for s in strategies
        }
        exit_times = {name: times[0] for name, times in cutoffs.items()}
        entry_untils = {
            s.name: (parse_hhmm(s.entry_until, "entry_until")
                     if session_grid is not None and s.entry_until is not None
                     else _strategy_entry_until(s))
            for s in strategies
        }
        pending_entry: dict[str, dict | None] = {s.name: None for s in strategies}

        for _, srow in session_spot.iterrows():
            ts = int(srow["ts"])

            # Cash available BEFORE bar `ts` executes; bar `ts` exits cannot fund bar `ts` entries.
            opening_cash_for_entries = free_cash - sum(
                pos["accrued_entry_fee"] for pos in open_pos.values() if pos is not None
            )

            # 1. Fill queued entries (decision_ts < ts) at bar `ts` OPEN against pre-bar-`t` cash.
            for s in strategies:
                pe = pending_entry[s.name]
                if (pe is None or open_pos[s.name] is not None or carried_unresolved[s.name]
                        or ts < pe["decision_ts"] + (1 + entry_delay) * 60):
                    continue
                pending_entry[s.name] = None
                sig = pe["signal"]
                reason = entry_block(s, sig.ts, ts, counts[s.name], realized[s.name], entry_delay=entry_delay)
                if reason or s.name in halted:
                    rejected_signals.append(dict(strategy=s.name, reason=reason or "loss_limit", decision_ts=sig.ts))
                    if reason in ("missing_entry_minute", "expired_contract"):
                        gaps += 1
                    continue
                if exit_mode in ("premium", "dual"):
                    cfg_def = _as_strategy_def(s)
                    if not can_enter(Decimal(str(round(realized[s.name], 2))), counts[s.name], cfg_def):
                        rejected_signals.append(
                            dict(strategy=s.name, reason="daily_budget_exhausted", decision_ts=sig.ts)
                        )
                        continue
                if not is_entry_window_open(ts, entry_untils[s.name]):
                    decisions.append(
                        {
                            "run_id": run_id,
                            "decision_id": _strategy_decision_id(s, day_iso, sig.ts, sig.direction),
                            "strategy": s.name,
                            "strategy_version": _strategy_version(s),
                            "session_date": day_iso,
                            "bar_ts": sig.ts,
                            "decision_ts": ts,
                            "action": "SKIP",
                            "reason": "outside_entry_window",
                            "strike": sig.strike,
                            "opt_type": sig.side,
                        }
                    )
                    continue

                eligible_attempts += 1
                key = (ts, s.underlying.upper(), s.expiry, float(sig.strike), sig.side)
                obar = opt_map.get(key)
                bad_reason = option_bar_error(obar)
                if bad_reason is not None:
                    missed_entries += 1
                    if bad_reason == "zero_volume_option_bar":
                        zero_volume_skipped += 1
                    elif bad_reason == "non_real_or_estimated_option_bar":
                        synthetic_exclusions += 1
                    rej = {
                        "strategy": s.name,
                        "session_date": day_iso,
                        "decision_ts": sig.ts,
                        "attempt_ts": ts,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "reason": bad_reason,
                    }
                    rejected_signals.append(rej)
                    decisions.append(
                        {
                            "run_id": run_id,
                            "decision_id": _strategy_decision_id(s, day_iso, sig.ts, sig.direction),
                            "strategy": s.name,
                            "strategy_version": _strategy_version(s),
                            "session_date": day_iso,
                            "bar_ts": sig.ts,
                            "decision_ts": ts,
                            "action": "MISS",
                            "reason": bad_reason,
                            "strike": sig.strike,
                            "opt_type": sig.side,
                        }
                    )
                    continue

                assert obar is not None
                priceable_entries += 1
                dated_lot = (
                    int(obar["lot_size"])
                    if (obar.get("lot_size") is not None and pd.notna(obar.get("lot_size")))
                    else (
                        int(lot_sizes_by_date[day_iso])
                        if (lot_sizes_by_date is not None and day_iso in lot_sizes_by_date)
                        else int(s.lot_size)
                    )
                )
                dated_tick = (
                    float(obar["tick_size"])
                    if (obar.get("tick_size") is not None and pd.notna(obar.get("tick_size")))
                    else _TICK_SIZE
                )
                raw_expiry = str(obar.get("expiry", s.expiry))
                locked = None
                try:
                    exp_date = date.fromisoformat(raw_expiry)
                    locked = LockedContract(
                        underlying=s.underlying,
                        expiry=exp_date,
                        strike=Decimal(str(int(round(float(sig.strike))))),
                        opt_type=sig.side,
                        lot_size=dated_lot,
                        tick_size=Decimal(str(dated_tick)),
                        exchange=str(getattr(s, "exchange", "NFO")),
                        product="MIS",
                    )
                except ValueError:
                    # Legacy runner.py placeholder expiry ("UNSPECIFIED") is non-ISO.
                    locked = None
                qty = int(s.lots) * (locked.lot_size if locked is not None else dated_lot)
                raw_open = float(obar["open"])
                fill_open = option_fill_price(raw_open, dated_tick, slippage_ticks, buy=True)
                req_premium = fill_open * qty
                est_entry_fee = option_entry_cost(
                    fill_open, qty, trade_date=day_iso, brokerage=strategy_brokerage(s)
                )
                req_total = round(req_premium + est_entry_fee, 2)
                dec_id = _strategy_decision_id(s, day_iso, sig.ts, sig.direction)
                if req_total > round(opening_cash_for_entries, 2):
                    rej = {
                        "strategy": s.name,
                        "decision_id": dec_id,
                        "session_date": day_iso,
                        "decision_ts": sig.ts,
                        "attempt_ts": ts,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "required_premium": round(req_premium, 2),
                        "estimated_fees": round(est_entry_fee, 2),
                        "free_cash": round(opening_cash_for_entries, 2),
                        "reason": "insufficient_capital",
                    }
                    rejected_signals.append(rej)
                    decisions.append(
                        {
                            "run_id": run_id,
                            "decision_id": dec_id,
                            "strategy": s.name,
                            "strategy_version": _strategy_version(s),
                            "session_date": day_iso,
                            "bar_ts": sig.ts,
                            "decision_ts": ts,
                            "action": "REJECT",
                            "reason": "insufficient_capital",
                            "strike": sig.strike,
                            "opt_type": sig.side,
                        }
                    )
                    continue

                opening_cash_for_entries -= req_total
                counts[s.name] += 1
                free_cash -= req_premium
                order_link = f"{dec_id}:entry"
                open_pos[s.name] = {
                    "signal": sig,
                    "decision_id": dec_id,
                    "order_link": order_link,
                    "locked": locked,
                    "tick_size": dated_tick,
                    "session_date": day_iso,
                    "decision_ts": sig.ts,
                    "entry_ts": ts,
                    "raw_entry_open": raw_open,
                    "entry_price": fill_open,
                    "last_mark": fill_open,
                    "mark_missing": False,
                    "accrued_entry_fee": est_entry_fee,
                    "reserved_cash": req_premium,
                    "qty": qty,
                    "pending_exit": None,
                    "delayed_bars": 0,
                }
                decisions.append(
                    {
                        "run_id": run_id,
                        "decision_id": dec_id,
                        "order_link": order_link,
                        "strategy": s.name,
                        "strategy_version": _strategy_version(s),
                        "session_date": day_iso,
                        "bar_ts": sig.ts,
                        "decision_ts": ts,
                        "action": "ENTER",
                        "reason": sig.reason,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "qty": qty,
                        "price": round(fill_open, 4),
                        "stop_spot": sig.stop_spot,
                        "target_spot": sig.target_spot,
                        "data_source": "REAL",
                    }
                )

            # 2. Fill queued exits (earliest_fill_ts <= ts) at bar `ts` OPEN.
            # Proceeds credit `free_cash` for NEXT bar only (not `opening_cash_for_entries`).
            for s in strategies:
                pos = open_pos[s.name]
                if pos is None or carried_unresolved[s.name]:
                    continue
                if pos["pending_exit"] is None and ts > int(pos["entry_ts"]) and ts_to_ist_time(ts) >= exit_times[s.name]:
                    pos["pending_exit"] = ExitTrigger(reason="scheduled", signal_bar_ts=ts - MINUTE_SECONDS, earliest_fill_ts=ts)
                trig: ExitTrigger | None = pos["pending_exit"]
                if ts_to_ist_time(ts) > cutoffs[s.name][1]:
                    continue
                if trig is None or ts < trig.earliest_fill_ts:
                    continue
                sig = pos["signal"]
                key = (ts, s.underlying.upper(), s.expiry, float(sig.strike), sig.side)
                obar = opt_map.get(key)
                bad_reason = option_bar_error(obar)
                if bad_reason is not None:
                    delayed_exits += 1
                    pos["delayed_bars"] += 1
                    if bad_reason == "zero_volume_option_bar":
                        zero_volume_skipped += 1
                    elif bad_reason == "non_real_or_estimated_option_bar":
                        synthetic_exclusions += 1
                    continue

                assert obar is not None
                pos_tick = float(pos.get("tick_size", _TICK_SIZE))
                raw_exit_open = float(obar["open"])
                exit_price = option_fill_price(raw_exit_open, pos_tick, slippage_ticks, buy=False)
                qty = pos["qty"]
                cost_info = option_round_trip_cost_breakdown(
                    pos["entry_price"], exit_price, qty, trade_date=day_iso, brokerage=strategy_brokerage(s)
                )
                cost = round(cost_info["total"], 2)
                gross = round((exit_price - pos["entry_price"]) * qty, 2)
                net = round(gross - cost, 2)
                slippage_rupees = round(
                    ((pos["entry_price"] - pos["raw_entry_open"]) + (raw_exit_open - exit_price)) * qty,
                    2,
                )
                realized[s.name] += net
                free_cash += pos["reserved_cash"] + net
                day_gross += gross
                day_charges += cost
                day_net += net
                day_trades += 1
                day_trade_tuples.append((pos["entry_price"], exit_price, qty))
                trade = {
                    "run_id": run_id,
                    "decision_id": pos.get("decision_id", ""),
                    "order_link": pos.get("order_link", ""),
                    "strategy": s.name,
                    "strategy_version": _strategy_version(s),
                    "session_date": day_iso,
                    "underlying": s.underlying.upper(),
                    "expiry": s.expiry,
                    "decision_ts": pos["decision_ts"],
                    "entry_ts": pos["entry_ts"],
                    "exit_signal_ts": trig.signal_bar_ts,
                    "exit_ts": ts,
                    "strike": sig.strike,
                    "opt_type": sig.side,
                    "qty": qty,
                    "entry_price": round(pos["entry_price"], 4),
                    "exit_price": round(exit_price, 4),
                    "gross_pnl": gross,
                    "brokerage": round(cost_info["brokerage"], 2),
                    "statutory_charges": round(cost_info["statutory_charges"], 2),
                    "cost": cost,
                    "slippage_embedded": slippage_rupees,
                    "net_pnl": net,
                    "exit_reason": trig.reason,
                    "delayed_bars": pos["delayed_bars"],
                    "ambiguous": False,
                    "entry_source": "REAL",
                    "exit_source": "REAL",
                    "estimated": False,
                }
                all_trades.append(trade)
                trades_by_strategy[s.name].append(trade)
                decisions.append(
                    {
                        "run_id": run_id,
                        "decision_id": pos.get("decision_id", ""),
                        "order_link": f"{pos.get('decision_id', '')}:exit",
                        "strategy": s.name,
                        "strategy_version": _strategy_version(s),
                        "session_date": day_iso,
                        "bar_ts": trig.signal_bar_ts,
                        "decision_ts": ts,
                        "action": "EXIT",
                        "reason": trig.reason,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "qty": qty,
                        "price": round(exit_price, 4),
                        "data_source": "REAL",
                    }
                )
                open_pos[s.name] = None

            # 3. Mark open positions & evaluate completed bar `ts` (including entry bar after fill!).
            bar_mark_missing = False
            for s in strategies:
                pos = open_pos[s.name]
                if pos is None or carried_unresolved[s.name]:
                    continue
                sig = pos["signal"]
                key = (ts, s.underlying.upper(), s.expiry, float(sig.strike), sig.side)
                obar_now = opt_map.get(key)
                if option_bar_error(obar_now) is None and obar_now is not None:
                    pos["last_mark"] = float(obar_now["close"])
                    pos["mark_missing"] = False
                    if (
                        exit_mode in ("premium", "dual")
                        and ts_to_ist_time(ts) <= cutoffs[s.name][1]
                    ):
                        prem_hit = _eval_premium_exit(
                            pos,
                            obar_now,
                            s,
                            bar_ts=ts,
                            fill_priority=fill_priority,
                        )
                        if prem_hit is not None:
                            prem_reason, raw_fill_dec, is_ambiguous = prem_hit
                            if is_ambiguous:
                                ambiguity_count += 1
                            pos_tick = float(pos.get("tick_size", _TICK_SIZE))
                            raw_exit = float(raw_fill_dec)
                            exit_price = option_fill_price(raw_exit, pos_tick, slippage_ticks, buy=False)
                            qty = pos["qty"]
                            cost_info = option_round_trip_cost_breakdown(
                                pos["entry_price"],
                                exit_price,
                                qty,
                                trade_date=day_iso,
                                brokerage=strategy_brokerage(s),
                            )
                            cost = round(cost_info["total"], 2)
                            gross = round((exit_price - pos["entry_price"]) * qty, 2)
                            net = round(gross - cost, 2)
                            slippage_rupees = round(
                                ((pos["entry_price"] - pos["raw_entry_open"]) + (raw_exit - exit_price)) * qty,
                                2,
                            )
                            realized[s.name] += net
                            free_cash += pos["reserved_cash"] + net
                            day_gross += gross
                            day_charges += cost
                            day_net += net
                            day_trades += 1
                            day_trade_tuples.append((pos["entry_price"], exit_price, qty))
                            trade = {
                                "run_id": run_id,
                                "decision_id": pos.get("decision_id", ""),
                                "order_link": pos.get("order_link", ""),
                                "strategy": s.name,
                                "strategy_version": _strategy_version(s),
                                "session_date": day_iso,
                                "underlying": s.underlying.upper(),
                                "expiry": s.expiry,
                                "decision_ts": pos["decision_ts"],
                                "entry_ts": pos["entry_ts"],
                                "exit_signal_ts": ts,
                                "exit_ts": ts,
                                "strike": sig.strike,
                                "opt_type": sig.side,
                                "qty": qty,
                                "entry_price": round(pos["entry_price"], 4),
                                "exit_price": round(exit_price, 4),
                                "gross_pnl": gross,
                                "brokerage": round(cost_info["brokerage"], 2),
                                "statutory_charges": round(cost_info["statutory_charges"], 2),
                                "cost": cost,
                                "slippage_embedded": slippage_rupees,
                                "net_pnl": net,
                                "exit_reason": prem_reason,
                                "delayed_bars": pos["delayed_bars"],
                                "ambiguous": is_ambiguous,
                                "entry_source": "REAL",
                                "exit_source": "REAL",
                                "estimated": False,
                            }
                            all_trades.append(trade)
                            trades_by_strategy[s.name].append(trade)
                            decisions.append(
                                {
                                    "run_id": run_id,
                                    "decision_id": pos.get("decision_id", ""),
                                    "order_link": f"{pos.get('decision_id', '')}:exit",
                                    "strategy": s.name,
                                    "strategy_version": _strategy_version(s),
                                    "session_date": day_iso,
                                    "bar_ts": ts,
                                    "decision_ts": ts,
                                    "action": "EXIT",
                                    "reason": prem_reason,
                                    "strike": sig.strike,
                                    "opt_type": sig.side,
                                    "qty": qty,
                                    "price": round(exit_price, 4),
                                    "ambiguous": is_ambiguous,
                                    "data_source": "REAL",
                                }
                            )
                            open_pos[s.name] = None
                            continue
                    pnl = realized[s.name] + (pos["last_mark"] - pos["entry_price"]) * pos["qty"] - pos["accrued_entry_fee"]
                    if pnl <= -getattr(s, "max_daily_loss", float("inf")):
                        halted.add(s.name)
                else:
                    # Never pretend stale mark is a current valid valuation; record gap & unknown risk.
                    pos["mark_missing"] = True
                    bar_mark_missing = True
                    gaps += 1
                    missing_marks += 1

                if pos["pending_exit"] is None:
                    if exit_mode in ("spot", "dual"):
                        trig = evaluate_exit_trigger(
                            sig,
                            bar_ts=ts,
                            loss_limit_hit=s.name in halted,
                            bar_high=float(srow["high"]),
                            bar_low=float(srow["low"]),
                            bar_close=float(srow["close"]),
                            exit_at=exit_times[s.name],
                        )
                        if trig is not None:
                            pos["pending_exit"] = trig
                    else:
                        if s.name in halted:
                            pos["pending_exit"] = ExitTrigger(
                                reason="loss_limit",
                                signal_bar_ts=ts,
                                earliest_fill_ts=ts + MINUTE_SECONDS,
                            )
                        elif ts_to_ist_time(ts + MINUTE_SECONDS) >= exit_times[s.name]:
                            pos["pending_exit"] = ExitTrigger(
                                reason="scheduled",
                                signal_bar_ts=ts,
                                earliest_fill_ts=ts + MINUTE_SECONDS,
                            )

            # 4. Queue new signals from completed bar `ts` strictly for the NEXT bar open (`ts + 60`).
            for s in strategies:
                if (
                    open_pos[s.name] is None
                    and pending_entry[s.name] is None
                    and not carried_unresolved[s.name]
                    and ts in sig_maps[s.name]
                ):
                    sig = sig_maps[s.name][ts]
                    scheduled_ts = ts + (1 + entry_delay) * MINUTE_SECONDS
                    if (ts_to_ist_date(scheduled_ts) == day_iso
                            and is_entry_window_open(scheduled_ts, entry_untils[s.name])):
                        pending_entry[s.name] = {"decision_ts": ts, "signal": sig}

            reserved_now = sum(
                pos["reserved_cash"]
                for pos in open_pos.values()
                if pos is not None
            )
            accrued_now = sum(
                pos.get("accrued_entry_fee", 0.0)
                for pos in open_pos.values()
                if pos is not None
            )
            if bar_mark_missing:
                equity_rows.append(
                    {
                        "ts": ts,
                        "cash": round(free_cash, 2),
                        "reserved": round(reserved_now, 2),
                        "marked_open": None,
                        "accrued_charges": round(accrued_now, 2),
                        "equity": None,
                        "peak": round(running_peak, 2),
                        "drawdown_rupees": None,
                        "drawdown_pct": None,
                        "mark_missing": True,
                    }
                )
            else:
                open_value = sum(
                    pos["last_mark"] * pos["qty"]
                    for pos in open_pos.values()
                    if pos is not None
                )
                equity = free_cash + open_value - accrued_now
                if equity > running_peak:
                    running_peak = equity
                dd_rs = max(0.0, running_peak - equity)
                dd_pct = (dd_rs / running_peak * 100.0) if running_peak > 0.0 else 0.0
                equity_points.append((pd.Timestamp(ts, unit="s", tz="UTC"), equity))
                equity_curve.append((ts, round(equity, 4)))
                equity_rows.append(
                    {
                        "ts": ts,
                        "cash": round(free_cash, 2),
                        "reserved": round(reserved_now, 2),
                        "marked_open": round(open_value, 2),
                        "accrued_charges": round(accrued_now, 2),
                        "equity": round(equity, 2),
                        "peak": round(running_peak, 2),
                        "drawdown_rupees": round(dd_rs, 2),
                        "drawdown_pct": round(dd_pct, 4),
                        "mark_missing": False,
                    }
                )

        # End of session: record unresolved exposure honestly and KEEP it open across sessions.
        day_open_qty = 0
        day_reserved = 0.0
        day_unresolved = 0
        for s in strategies:
            pos = open_pos[s.name]
            if pos is not None:
                day_open_qty += int(pos["qty"])
                day_reserved += float(pos["reserved_cash"])
                day_unresolved += 1
                carried_unresolved[s.name] = True
                if s.name not in unresolved_recorded:
                    unresolved_recorded.add(s.name)
                    sig = pos["signal"]
                    trig = pos["pending_exit"]
                    unresolved_positions.append(
                        {
                            "strategy": s.name,
                            "session_date": pos["session_date"],
                            "underlying": s.underlying.upper(),
                            "expiry": s.expiry,
                            "decision_ts": pos["decision_ts"],
                            "entry_ts": pos["entry_ts"],
                            "strike": sig.strike,
                            "opt_type": sig.side,
                            "qty": pos["qty"],
                            "entry_price": round(pos["entry_price"], 4),
                            "last_mark": round(pos["last_mark"], 4),
                            "pending_exit_reason": trig.reason if trig is not None else None,
                            "status": "UNRESOLVED",
                        }
                    )

        gaps += sum(pe is not None for pe in pending_entry.values())
        day_open_r = round(day_opening_cash, 2)
        day_close_r = round(free_cash, 2)
        day_net_r = round(day_net, 2)
        day_residual = round(day_close_r - (day_open_r + day_net_r), 2) if day_open_qty == 0 else None
        grouping_delta = 0.0
        if len(day_trade_tuples) >= 2 and len(strategies) == 1:
            grouping_delta = compare_contract_note_grouping(
                day_trade_tuples, trade_date=day_iso, brokerage=strategy_brokerage(strategies[0])
            )["delta"]
        daily_reconciliation.append(
            {
                "session_date": day_iso,
                "opening_cash": day_open_r,
                "closing_cash": day_close_r,
                "reserved_capital": round(day_reserved, 2),
                "gross_pnl": round(day_gross, 2),
                "charges": round(day_charges, 2),
                "net_pnl": day_net_r,
                "residual": day_residual,
                "note_grouping_delta": round(grouping_delta, 2),
                "trades_closed": day_trades,
                "open_qty": day_open_qty,
                "unresolved_count": day_unresolved,
                "coverage_gaps": gaps - gaps_before + missed_entries - misses_before,
            }
        )

    session_incomplete = len(unresolved_positions) > 0
    real_only = [t for t in all_trades if not t["estimated"]]
    if all_trades:
        coverage: float | None = round(len(real_only) / len(all_trades) * 100.0, 2)
        low_coverage = session_incomplete or (coverage < 95.0)
    else:
        coverage = None
        low_coverage = session_incomplete

    entry_coverage: float | None = (
        round(priceable_entries / eligible_attempts * 100.0, 2) if eligible_attempts > 0 else None
    )
    data_quality = {
        "candidates": candidates_count,
        "eligible_attempts": eligible_attempts,
        "priceable_entries": priceable_entries,
        "missed_entries": missed_entries,
        "coverage_gaps": gaps,
        "rejected_signals": len(rejected_signals),
        "filled_trades": len(all_trades),
        "delayed_exits": delayed_exits,
        "zero_volume_skipped": zero_volume_skipped,
        "synthetic_exclusions": synthetic_exclusions,
        "missing_marks": missing_marks,
        "ambiguity_count": ambiguity_count,
        "unresolved_count": len(unresolved_positions),
        "real_closed_coverage_pct": coverage,
        "entry_coverage_pct": entry_coverage,
        "exit_mode": exit_mode,
        "fill_priority": fill_priority,
    }

    closing_wealth = equity_points[-1][1] if equity_points else float(capital)
    perf = None
    low_coverage = low_coverage or bool(gaps or missed_entries)
    if equity_points and all_trades and not session_incomplete:
        eq = pd.Series([v for _, v in equity_points], index=[t for t, _ in equity_points], dtype=float)
        trades_df = _trades_to_metrics_frame(all_trades)
        perf = metrics.analyse(eq, exchanges="NFO", trades=trades_df, opening_wealth=float(capital))

    return PortfolioSummary(
        all_trades=all_trades,
        trades_by_strategy=trades_by_strategy,
        real_coverage_pct=coverage,
        low_coverage=low_coverage,
        sessions_processed=len(sessions),
        opening_wealth=float(capital),
        closing_wealth=round(closing_wealth, 4),
        net_pnl=round(closing_wealth - float(capital), 4),
        performance=perf,
        rejected_signals=rejected_signals,
        unresolved_positions=unresolved_positions,
        session_incomplete=session_incomplete,
        data_quality=data_quality,
        decisions=decisions,
        daily_reconciliation=daily_reconciliation,
        equity_curve=equity_curve,
        equity_rows=equity_rows,
        run_id=run_id,
    )


def run_independent_backtests(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    strategies: list[StrategySpec],
    *,
    capital: float,
    slippage_ticks: int = 2,
    lot_sizes_by_date: dict[str, int] | None = None,
    run_id: str = "",
    session_terms: dict[str, tuple[str, int]] | None = None,
    exit_mode: Literal["premium", "spot", "dual"] = "premium",
    fill_priority: Literal["stop_first", "target_first"] = "stop_first",
) -> dict[str, PortfolioSummary]:
    """Run each strategy independently with identical starting capital and inputs."""
    if not strategies:
        raise ValueError("Provide at least one strategy")
    names = [s.name for s in strategies]
    if len(names) != len(set(names)):
        raise ValueError("Strategy names must be unique")
    results: dict[str, PortfolioSummary] = {}
    for s in strategies:
        s_run_id = f"{run_id}:{s.name}" if run_id else ""
        results[s.name] = run_portfolio_backtest(
            spot_1m,
            options_1m,
            [s],
            capital=capital,
            slippage_ticks=slippage_ticks,
            lot_sizes_by_date=lot_sizes_by_date,
            run_id=s_run_id,
            session_terms=session_terms,
            exit_mode=exit_mode,
            fill_priority=fill_priority,
        )
    return results


def compare_exit_modes(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    strategies: list[StrategySpec],
    *,
    capital: float,
    slippage_ticks: int = 2,
    lot_sizes_by_date: dict[str, int] | None = None,
    run_id: str = "",
    session_terms: dict[str, tuple[str, int]] | None = None,
) -> dict[str, dict[str, PortfolioSummary]]:
    """Compare premium-only, Spot baseline, dual-exit, and target-first sensitivity on identical data."""
    scenarios: dict[str, tuple[Literal["premium", "spot", "dual"], Literal["stop_first", "target_first"], int]] = {
        "premium_stop_first": ("premium", "stop_first", int(slippage_ticks)),
        "premium_target_first": ("premium", "target_first", int(slippage_ticks)),
        "premium_high_slippage": ("premium", "stop_first", int(slippage_ticks) + 2),
        "spot_baseline": ("spot", "stop_first", int(slippage_ticks)),
        "dual_exit_research": ("dual", "stop_first", int(slippage_ticks)),
    }
    return {
        label: run_independent_backtests(
            spot_1m,
            options_1m,
            strategies,
            capital=capital,
            slippage_ticks=slip,
            lot_sizes_by_date=lot_sizes_by_date,
            run_id=f"{run_id}:{label}" if run_id else label,
            session_terms=session_terms,
            exit_mode=mode,
            fill_priority=prio,
        )
        for label, (mode, prio, slip) in scenarios.items()
    }


def _merge_partition_summaries(
    parts: list[PortfolioSummary],
    strategies: list[StrategySpec],
    *,
    capital: float,
    run_id: str = "",
) -> PortfolioSummary:
    from prism.backtest.runner import _trades_to_metrics_frame, metrics

    all_trades: list[dict] = []
    trades_by_strategy: dict[str, list[dict]] = {s.name: [] for s in strategies}
    rejected_signals: list[dict] = []
    unresolved_positions: list[dict] = []
    decisions: list[dict] = []
    daily_reconciliation: list[dict] = []
    equity_curve: list[tuple[int, float]] = []
    equity_rows: list[dict] = []

    dq_sum_keys = (
        "candidates",
        "eligible_attempts",
        "priceable_entries",
        "missed_entries",
        "coverage_gaps",
        "rejected_signals",
        "filled_trades",
        "delayed_exits",
        "zero_volume_skipped",
        "synthetic_exclusions",
        "missing_marks",
        "ambiguity_count",
    )
    dq_totals = {k: 0 for k in dq_sum_keys}
    sessions_processed = 0
    session_incomplete = False

    for p in parts:
        all_trades.extend(p.all_trades)
        for name, ts in p.trades_by_strategy.items():
            trades_by_strategy.setdefault(name, []).extend(ts)
        rejected_signals.extend(p.rejected_signals)
        unresolved_positions.extend(p.unresolved_positions)
        decisions.extend(p.decisions)
        daily_reconciliation.extend(p.daily_reconciliation)
        equity_curve.extend(p.equity_curve)
        equity_rows.extend(p.equity_rows)
        sessions_processed += p.sessions_processed
        session_incomplete = session_incomplete or p.session_incomplete
        for k in dq_sum_keys:
            dq_totals[k] += int(p.data_quality.get(k, 0))

    real_only = [t for t in all_trades if not t.get("estimated")]
    if all_trades:
        coverage: float | None = round(len(real_only) / len(all_trades) * 100.0, 2)
    else:
        coverage = None
    entry_coverage: float | None = (
        round(dq_totals["priceable_entries"] / dq_totals["eligible_attempts"] * 100.0, 2)
        if dq_totals["eligible_attempts"] > 0
        else None
    )
    dq_totals["unresolved_count"] = len(unresolved_positions)
    dq_totals["real_closed_coverage_pct"] = coverage
    dq_totals["entry_coverage_pct"] = entry_coverage
    if parts:
        dq_totals["exit_mode"] = parts[-1].data_quality.get("exit_mode", "premium")
        dq_totals["fill_priority"] = parts[-1].data_quality.get("fill_priority", "stop_first")

    closing_wealth = equity_curve[-1][1] if equity_curve else float(capital)
    low_coverage = session_incomplete or bool(dq_totals["coverage_gaps"] or dq_totals["missed_entries"]) or (
        coverage is not None and coverage < 95.0
    )
    perf = None
    if equity_curve and all_trades and not session_incomplete:
        eq = pd.Series(
            [v for _, v in equity_curve],
            index=[pd.Timestamp(t, unit="s", tz="UTC") for t, _ in equity_curve],
            dtype=float,
        )
        trades_df = _trades_to_metrics_frame(all_trades)
        perf = metrics.analyse(eq, exchanges="NFO", trades=trades_df, opening_wealth=float(capital))

    return PortfolioSummary(
        all_trades=all_trades,
        trades_by_strategy=trades_by_strategy,
        real_coverage_pct=coverage,
        low_coverage=low_coverage,
        sessions_processed=sessions_processed,
        opening_wealth=float(capital),
        closing_wealth=round(closing_wealth, 4),
        net_pnl=round(closing_wealth - float(capital), 4),
        performance=perf,
        rejected_signals=rejected_signals,
        unresolved_positions=unresolved_positions,
        session_incomplete=session_incomplete,
        data_quality=dq_totals,
        decisions=decisions,
        daily_reconciliation=daily_reconciliation,
        equity_curve=equity_curve,
        equity_rows=equity_rows,
        run_id=run_id,
    )


def run_partitioned_backtest(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    strategies: list[StrategySpec],
    *,
    capital: float,
    slippage_ticks: int = 2,
    lot_sizes_by_date: dict[str, int] | None = None,
    run_id: str = "",
    snapshot_fingerprint: str = "",
    checkpoint_path: str | None = None,
    exit_mode: Literal["premium", "spot", "dual"] = "premium",
    fill_priority: Literal["stop_first", "target_first"] = "stop_first",
) -> PortfolioSummary:
    """Replay one calendar month per partition while preserving cash/equity/unresolved continuity.

    Refuses resume when a checkpoint's snapshot_fingerprint disagrees with the current run.
    """
    import json
    from pathlib import Path

    if capital <= 0:
        raise ValueError("capital must be positive")
    if not strategies:
        raise ValueError("Provide at least one strategy")

    if checkpoint_path is not None:
        cp_file = Path(checkpoint_path)
        if cp_file.is_file():
            saved = json.loads(cp_file.read_text(encoding="utf-8"))
            if saved.get("snapshot_fingerprint") != snapshot_fingerprint:
                raise ValueError(
                    "Checkpoint snapshot_fingerprint mismatch; refusing resume after input/config change"
                )

    if spot_1m.empty:
        return run_portfolio_backtest(
            spot_1m,
            options_1m,
            strategies,
            capital=capital,
            slippage_ticks=slippage_ticks,
            lot_sizes_by_date=lot_sizes_by_date,
            run_id=run_id,
            exit_mode=exit_mode,
            fill_priority=fill_priority,
        )

    spot_work = spot_1m.sort_values("ts", kind="mergesort").copy()
    spot_work["_month"] = [ts_to_ist_date(int(t))[:7] for t in spot_work["ts"]]
    months = sorted(spot_work["_month"].unique())

    if not options_1m.empty:
        opt_work = options_1m.copy()
        opt_work["_month"] = [ts_to_ist_date(int(t))[:7] for t in opt_work["ts"]]
    else:
        opt_work = options_1m.copy()

    parts: list[PortfolioSummary] = []
    running_cash = float(capital)
    running_peak = float(capital)
    prior_spot_tail: pd.DataFrame | None = None
    completed_months: list[str] = []
    has_unresolved = False

    max_prior_sessions = max(
        (
            int(getattr(getattr(s, "requirements", None), "prior_trading_sessions", 0))
            for s in strategies
        ),
        default=0,
    )

    for month in months:
        m_spot = spot_work.loc[spot_work["_month"] == month].drop(columns=["_month"]).reset_index(drop=True)
        m_opt = (
            opt_work.loc[opt_work["_month"] == month].drop(columns=["_month"]).reset_index(drop=True)
            if not opt_work.empty
            else opt_work
        )
        if has_unresolved:
            # Stop scoring later sessions when prior exposure remained unresolved.
            break
        part = run_portfolio_backtest(
            m_spot,
            m_opt,
            strategies,
            capital=running_cash,
            slippage_ticks=slippage_ticks,
            lot_sizes_by_date=lot_sizes_by_date,
            run_id=f"{run_id}:{month}" if run_id else month,
            initial_peak=running_peak,
            prior_spot_history=prior_spot_tail,
            exit_mode=exit_mode,
            fill_priority=fill_priority,
        )
        parts.append(part)
        running_cash = float(part.closing_wealth)
        if part.equity_curve:
            running_peak = max(running_peak, max(eq for _, eq in part.equity_curve))
        if max_prior_sessions > 0 and not m_spot.empty:
            m_dates = sorted({ts_to_ist_date(int(t)) for t in m_spot["ts"]})
            keep_dates = set(m_dates[-max_prior_sessions:])
            prior_spot_tail = m_spot.loc[
                [ts_to_ist_date(int(t)) in keep_dates for t in m_spot["ts"]]
            ].reset_index(drop=True)
        if part.session_incomplete:
            has_unresolved = True
        completed_months.append(month)

    merged = _merge_partition_summaries(parts, strategies, capital=capital, run_id=run_id)
    if checkpoint_path is not None:
        cp_file = Path(checkpoint_path)
        cp_file.parent.mkdir(parents=True, exist_ok=True)
        cp_file.write_text(
            json.dumps(
                {
                    "snapshot_fingerprint": snapshot_fingerprint,
                    "completed_months": completed_months,
                    "closing_wealth": merged.closing_wealth,
                    "sessions_processed": merged.sessions_processed,
                    "session_incomplete": merged.session_incomplete,
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
    return merged
