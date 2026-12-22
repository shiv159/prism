"""Standalone Spot-signal backtester delegating to the unified causal portfolio engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import pandas as pd
from openalgo.backtest import metrics

from prism.core.decisions import validate_cutoffs


@dataclass(frozen=True)
class BacktestSummary:
    all_trades: list[dict]
    real_only_trades: list[dict]
    real_coverage_pct: float | None
    low_coverage: bool
    net_pnl: float
    opening_wealth: float
    closing_wealth: float
    performance: object | None
    rejected_signals: list[dict] = field(default_factory=list)
    unresolved_positions: list[dict] = field(default_factory=list)
    session_incomplete: bool = False
    data_quality: dict = field(default_factory=dict)


def _normalize_single_contract_options(
    options_1m: pd.DataFrame,
    *,
    underlying: str | None = None,
    expiry: str | None = None,
) -> tuple[pd.DataFrame, str, str]:
    """Validate single-contract scoping and return normalized dated options DataFrame."""
    u_resolved = underlying.upper() if underlying is not None else "NIFTY"
    e_resolved = str(expiry) if expiry is not None else "UNSPECIFIED"
    if options_1m.empty:
        return options_1m.copy(), u_resolved, e_resolved

    df = options_1m.copy()
    if "underlying" in df.columns:
        unique_u = sorted({str(x).upper() for x in df["underlying"].dropna().unique()})
        if underlying is not None:
            df = df[df["underlying"].astype(str).str.upper() == u_resolved]
        elif len(unique_u) > 1:
            raise ValueError(
                f"options_1m contains multiple underlyings {unique_u}; pass underlying explicitly."
            )
        elif unique_u:
            u_resolved = unique_u[0]
    else:
        df["underlying"] = u_resolved

    if "expiry" in df.columns:
        unique_e = sorted({str(x) for x in df["expiry"].dropna().unique()})
        if expiry is not None:
            df = df[df["expiry"].astype(str) == e_resolved]
        elif len(unique_e) > 1:
            raise ValueError(
                f"options_1m contains multiple expiries {unique_e}; pass expiry explicitly."
            )
        elif unique_e:
            e_resolved = unique_e[0]
    else:
        df["expiry"] = e_resolved

    return df, u_resolved, e_resolved


def _trades_to_metrics_frame(trades: list[dict]) -> pd.DataFrame:
    """Map PRISM trade records to openalgo.backtest.metrics required columns."""
    rows = []
    for t in trades:
        gross = round(float(t["gross_pnl"]), 2)
        costs_val = round(float(t["cost"]), 2)
        net = round(gross - costs_val, 2)
        rows.append(
            {
                "entry_time": pd.Timestamp(int(t["entry_ts"]), unit="s", tz="UTC"),
                "exit_time": pd.Timestamp(int(t["exit_ts"]), unit="s", tz="UTC"),
                "entry_price": float(t["entry_price"]),
                "exit_price": float(t["exit_price"]),
                "quantity": int(t["qty"]),
                "side": "BUY",
                "gross_pnl": gross,
                "costs": costs_val,
                "net_pnl": net,
                "exit_reason": t["exit_reason"],
            }
        )
    return pd.DataFrame(rows)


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
    underlying: str | None = None,
    expiry: str | None = None,
) -> BacktestSummary:
    """Run causal next-open Spot-signal option backtest as a portfolio of one."""
    from prism.backtest.portfolio import OrbStrategy, run_portfolio_backtest

    validate_cutoffs(exit_at, square_off_cutoff)
    if capital <= 0 or lots < 1 or lot_size < 1:
        raise ValueError("capital, lots, and lot_size must be positive")

    norm_opts, u_resolved, e_resolved = _normalize_single_contract_options(
        options_1m, underlying=underlying, expiry=expiry
    )
    strat = OrbStrategy(
        name="Orb",
        underlying=u_resolved,
        expiry=e_resolved,
        lots=int(lots),
        lot_size=int(lot_size),
        range_minutes=int(range_minutes),
        rr=float(rr),
        side_filter=side_filter,
        exit_at=exit_at,
        square_off_cutoff=square_off_cutoff,
        step=int(step),
        strike_offset=int(strike_offset),
    )
    res = run_portfolio_backtest(
        spot_1m,
        norm_opts,
        [strat],
        capital=float(capital),
        slippage_ticks=int(slippage_ticks),
        exit_mode="spot",
    )
    real_only = [t for t in res.all_trades if not t["estimated"]]
    return BacktestSummary(
        all_trades=res.all_trades,
        real_only_trades=real_only,
        real_coverage_pct=res.real_coverage_pct,
        low_coverage=res.low_coverage,
        net_pnl=res.net_pnl,
        opening_wealth=res.opening_wealth,
        closing_wealth=res.closing_wealth,
        performance=res.performance,
        rejected_signals=res.rejected_signals,
        unresolved_positions=res.unresolved_positions,
        session_incomplete=res.session_incomplete,
        data_quality=res.data_quality,
    )
