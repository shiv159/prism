"""Multi-session, multi-strategy causal portfolio replay with shared cash."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Protocol

import pandas as pd

from prism.backtest.runner import _trades_to_metrics_frame, metrics
from prism.core.ema import evaluate_ema_crossover
from prism.core.orb import _IST, SpotSignal, _ts_to_ist_time, evaluate_orb, validate_cutoffs
from prism.core.reference import option_round_trip_cost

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
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    step: int = 50
    strike_offset: int = 0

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
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    step: int = 50
    strike_offset: int = 0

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


def run_portfolio_backtest(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    strategies: list[StrategySpec],
    *,
    capital: float,
    slippage_ticks: int = 2,
    lot_sizes_by_date: dict[str, int] | None = None,
) -> PortfolioSummary:
    """Replay multiple strategies across IST sessions with one shared cash pool.

    Conflict rule: deterministic strategy list order (earlier strategy reserves capital first).
    """
    if capital <= 0:
        raise ValueError("capital must be positive")
    if not strategies:
        raise ValueError("Provide at least one strategy")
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
    equity_points: list[tuple[pd.Timestamp, float]] = []

    if spot_1m.empty:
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
        )

    spot_work = spot_1m.sort_values("ts", kind="mergesort").copy()
    spot_work["_ist_date"] = [
        datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(_IST).date().isoformat()
        for t in spot_work["ts"]
    ]
    sessions = list(spot_work.groupby("_ist_date", sort=True))

    for day_iso, day_df in sessions:
        session_spot = day_df.drop(columns=["_ist_date"]).reset_index(drop=True)
        # Daily reset: fresh signals, fresh open positions, fresh pending entries per session.
        sig_maps: dict[str, dict[int, SpotSignal]] = {
            s.name: {sig.ts: sig for sig in s.evaluate_session(session_spot)}
            for s in strategies
        }
        exit_times = {s.name: validate_cutoffs(s.exit_at, s.square_off_cutoff)[0] for s in strategies}
        open_pos: dict[str, dict | None] = {s.name: None for s in strategies}
        pending_entry: dict[str, dict | None] = {s.name: None for s in strategies}

        for _, srow in session_spot.iterrows():
            ts = int(srow["ts"])
            ist_time = _ts_to_ist_time(ts)

            # 1. Process exits first to release capital deterministically before new entries.
            for s in strategies:
                pos = open_pos[s.name]
                if pos is None:
                    continue
                sig = pos["signal"]
                key = (ts, s.underlying.upper(), s.expiry, float(sig.strike), sig.side)
                obar = opt_map.get(key)
                if obar is not None:
                    pos["last_mark"] = float(obar["close"])

                reason = pos["pending_exit_reason"]
                if reason is None:
                    adverse = float(srow["low"]) if sig.direction == 1 else float(srow["high"])
                    favorable = float(srow["close"])
                    if sig.direction * (adverse - sig.stop_spot) <= 0:
                        reason = "stop"
                    elif sig.direction * (favorable - sig.target_spot) >= 0:
                        reason = "target"
                    elif ist_time >= exit_times[s.name]:
                        reason = "scheduled"
                    if reason is not None:
                        pos["pending_exit_reason"] = reason

                if reason is not None and obar is not None:
                    exit_price = max(_TICK_SIZE, float(obar["close"]) - slippage)
                    exit_source = str(obar["fill_source"])
                    exit_est = bool(obar["estimated"]) or exit_source != "REAL"
                    cost = round(
                        option_round_trip_cost(pos["entry_price"], exit_price, pos["qty"], trade_date=day_iso),
                        2,
                    )
                    gross = round((exit_price - pos["entry_price"]) * pos["qty"], 2)
                    net = round(gross - cost, 2)
                    free_cash += pos["reserved_cash"] + net
                    trade = {
                        "strategy": s.name,
                        "session_date": day_iso,
                        "underlying": s.underlying.upper(),
                        "expiry": s.expiry,
                        "decision_ts": pos["decision_ts"],
                        "entry_ts": pos["entry_ts"],
                        "exit_ts": ts,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "qty": pos["qty"],
                        "entry_price": round(pos["entry_price"], 4),
                        "exit_price": round(exit_price, 4),
                        "gross_pnl": gross,
                        "cost": cost,
                        "net_pnl": net,
                        "exit_reason": reason,
                        "entry_source": "REAL",
                        "exit_source": exit_source,
                        "estimated": exit_est,
                    }
                    all_trades.append(trade)
                    trades_by_strategy[s.name].append(trade)
                    open_pos[s.name] = None

            # 2. Process queued next-bar entries in deterministic strategy list order.
            for s in strategies:
                pe = pending_entry[s.name]
                if pe is None or open_pos[s.name] is not None or ts <= pe["decision_ts"]:
                    continue
                pending_entry[s.name] = None
                sig = pe["signal"]
                key = (ts, s.underlying.upper(), s.expiry, float(sig.strike), sig.side)
                obar = opt_map.get(key)
                if obar is None or str(obar.get("fill_source")) != "REAL" or bool(obar.get("estimated")):
                    rejected_signals.append(
                        {
                            "strategy": s.name,
                            "session_date": day_iso,
                            "decision_ts": sig.ts,
                            "attempt_ts": ts,
                            "strike": sig.strike,
                            "opt_type": sig.side,
                            "reason": "non_real_or_missing_option_bar",
                        }
                    )
                    continue
                dated_lot = (
                    int(lot_sizes_by_date[day_iso])
                    if (lot_sizes_by_date is not None and day_iso in lot_sizes_by_date)
                    else int(s.lot_size)
                )
                qty = int(s.lots) * dated_lot
                fill_open = float(obar.get("open", obar["close"])) + slippage
                req_premium = fill_open * qty
                if req_premium > free_cash:
                    rejected_signals.append(
                        {
                            "strategy": s.name,
                            "session_date": day_iso,
                            "decision_ts": sig.ts,
                            "attempt_ts": ts,
                            "strike": sig.strike,
                            "opt_type": sig.side,
                            "required_premium": round(req_premium, 2),
                            "free_cash": round(free_cash, 2),
                            "reason": "insufficient_capital",
                        }
                    )
                    continue
                free_cash -= req_premium
                open_pos[s.name] = {
                    "signal": sig,
                    "decision_ts": sig.ts,
                    "entry_ts": ts,
                    "entry_price": fill_open,
                    "last_mark": fill_open,
                    "reserved_cash": req_premium,
                    "qty": qty,
                    "pending_exit_reason": None,
                }

            # 3. Queue new signals for the next bar.
            for s in strategies:
                if open_pos[s.name] is None and pending_entry[s.name] is None and ts in sig_maps[s.name]:
                    pending_entry[s.name] = {"decision_ts": ts, "signal": sig_maps[s.name][ts]}

            open_value = sum(
                pos["last_mark"] * pos["qty"]
                for pos in open_pos.values()
                if pos is not None
            )
            equity_points.append((pd.Timestamp(ts, unit="s", tz="UTC"), free_cash + open_value))

        # End of session: record any unresolved exposure honestly (never drop it!).
        for s in strategies:
            pos = open_pos[s.name]
            if pos is not None:
                sig = pos["signal"]
                unresolved_positions.append(
                    {
                        "strategy": s.name,
                        "session_date": day_iso,
                        "underlying": s.underlying.upper(),
                        "expiry": s.expiry,
                        "decision_ts": pos["decision_ts"],
                        "entry_ts": pos["entry_ts"],
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "qty": pos["qty"],
                        "pending_exit_reason": pos["pending_exit_reason"],
                        "status": "UNRESOLVED",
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

    closing_wealth = equity_points[-1][1] if equity_points else float(capital)
    perf = None
    if equity_points and all_trades:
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
    )
