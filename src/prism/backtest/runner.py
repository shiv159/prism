"""Thin Spot-signal backtester using public OpenAlgo metrics & costs only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import pandas as pd
from openalgo.backtest import metrics

from prism.core.orb import _ts_to_ist_time, evaluate_orb, validate_cutoffs
from prism.core.reference import option_round_trip_cost

_TICK_SIZE = 0.05


@dataclass(frozen=True)
class BacktestSummary:
    all_trades: list[dict]
    real_only_trades: list[dict]
    real_coverage_pct: float
    low_coverage: bool
    net_pnl: float
    opening_wealth: float
    closing_wealth: float
    performance: object | None


def _opt_bar_map(options_1m: pd.DataFrame) -> dict[tuple[int, float, str], dict]:
    lookup: dict[tuple[int, float, str], dict] = {}
    if options_1m.empty:
        return lookup
    for _, row in options_1m.iterrows():
        key = (int(row["ts"]), float(row["strike"]), str(row["opt_type"]).upper())
        lookup[key] = row.to_dict()
    return lookup


def run_spot_backtest(
    spot_1m: pd.DataFrame,
    options_1m: pd.DataFrame,
    *,
    capital: float,
    lots: int = 1,
    lot_size: int = 65,
    rr: float = 2.0,
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH",
    exit_at: str = "15:05",
    square_off_cutoff: str = "15:10",
    slippage_ticks: int = 2,
    range_minutes: int = 15,
    step: int = 50,
    strike_offset: int = 0,
) -> BacktestSummary:
    """Run causal Spot-signal option backtest rejecting entries on missing/B76_SYNTH bars."""
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff)
    if capital <= 0 or lots < 1 or lot_size < 1:
        raise ValueError("capital, lots, and lot_size must be positive")

    qty = int(lots) * int(lot_size)
    slippage = float(slippage_ticks) * _TICK_SIZE
    spot_sorted = spot_1m.sort_values("ts", kind="mergesort").reset_index(drop=True)
    opt_map = _opt_bar_map(options_1m)

    signals = evaluate_orb(
        spot_sorted,
        range_minutes=range_minutes,
        rr=rr,
        exit_at=exit_at,
        square_off_cutoff=square_off_cutoff,
        latch=None,
        step=step,
        strike_offset=strike_offset,
        side_filter=side_filter,
    )
    signal_by_ts = {s.ts: s for s in signals}

    all_trades: list[dict] = []
    open_pos: dict | None = None
    equity_points: list[tuple[pd.Timestamp, float]] = []
    cash = float(capital)

    for _, srow in spot_sorted.iterrows():
        ts = int(srow["ts"])
        ist_time = _ts_to_ist_time(ts)

        if open_pos is not None:
            sig = open_pos["signal"]
            adverse = float(srow["low"]) if sig.direction == 1 else float(srow["high"])
            favorable = float(srow["close"])
            exit_reason: str | None = None
            if sig.direction * (adverse - sig.stop_spot) <= 0:
                exit_reason = "stop"
            elif sig.direction * (favorable - sig.target_spot) >= 0:
                exit_reason = "target"
            elif ist_time >= t_exit:
                exit_reason = "scheduled"

            if exit_reason is not None:
                obar = opt_map.get((ts, float(sig.strike), sig.side))
                if obar is not None:
                    exit_price = max(_TICK_SIZE, float(obar["close"]) - slippage)
                    exit_source = str(obar["fill_source"])
                    exit_estimated = bool(obar["estimated"]) or exit_source != "REAL"
                    trade_day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                    cost = option_round_trip_cost(
                        open_pos["entry_price"],
                        exit_price,
                        qty,
                        trade_date=trade_day,
                    )
                    gross = (exit_price - open_pos["entry_price"]) * qty
                    net = gross - cost
                    cash += net
                    all_trades.append(
                        {
                            "entry_ts": open_pos["entry_ts"],
                            "exit_ts": ts,
                            "strike": sig.strike,
                            "opt_type": sig.side,
                            "qty": qty,
                            "entry_price": round(open_pos["entry_price"], 4),
                            "exit_price": round(exit_price, 4),
                            "gross_pnl": round(gross, 4),
                            "cost": round(cost, 4),
                            "net_pnl": round(net, 4),
                            "exit_reason": exit_reason,
                            "entry_source": open_pos["entry_source"],
                            "exit_source": exit_source,
                            "estimated": exit_estimated,
                        }
                    )
                    open_pos = None

        if open_pos is None and ts in signal_by_ts:
            sig = signal_by_ts[ts]
            obar = opt_map.get((ts, float(sig.strike), sig.side))
            # Hard rule: NEVER enter on missing or B76_SYNTH bar.
            if (
                obar is not None
                and str(obar.get("fill_source")) == "REAL"
                and not bool(obar.get("estimated"))
            ):
                open_pos = {
                    "signal": sig,
                    "entry_ts": ts,
                    "entry_price": float(obar["close"]) + slippage,
                    "entry_source": "REAL",
                }

        equity_points.append((pd.Timestamp(ts, unit="s", tz="UTC"), cash))

    real_only = [t for t in all_trades if not t["estimated"]]
    coverage = (len(real_only) / len(all_trades) * 100.0) if all_trades else 100.0
    low_coverage = bool(all_trades) and coverage < 95.0

    perf = None
    if equity_points:
        eq = pd.Series([v for _, v in equity_points], index=[t for t, _ in equity_points], dtype=float)
        trades_df = pd.DataFrame(all_trades) if all_trades else None
        try:
            perf = metrics.analyse(eq, exchanges="NFO", trades=trades_df, opening_wealth=float(capital))
        except Exception:
            perf = None

    return BacktestSummary(
        all_trades=all_trades,
        real_only_trades=real_only,
        real_coverage_pct=round(coverage, 2),
        low_coverage=low_coverage,
        net_pnl=round(cash - float(capital), 4),
        opening_wealth=float(capital),
        closing_wealth=round(cash, 4),
        performance=perf,
    )
