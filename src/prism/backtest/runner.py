"""Thin Spot-signal backtester addressing docs/report.md findings #1-#3."""

from __future__ import annotations

from dataclasses import dataclass, field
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
    real_coverage_pct: float | None
    low_coverage: bool
    net_pnl: float
    opening_wealth: float
    closing_wealth: float
    performance: object | None
    rejected_signals: list[dict] = field(default_factory=list)
    unresolved_positions: list[dict] = field(default_factory=list)
    session_incomplete: bool = False


def _opt_bar_map(
    options_1m: pd.DataFrame,
    *,
    underlying: str | None = None,
    expiry: str | None = None,
) -> dict[tuple[int, float, str], dict]:
    """Index options strictly to one dated contract (underlying + expiry)."""
    lookup: dict[tuple[int, float, str], dict] = {}
    if options_1m.empty:
        return lookup

    df = options_1m
    if "underlying" in df.columns:
        unique_u = sorted({str(x).upper() for x in df["underlying"].dropna().unique()})
        if underlying is not None:
            df = df[df["underlying"].astype(str).str.upper() == underlying.upper()]
        elif len(unique_u) > 1:
            raise ValueError(f"options_1m contains multiple underlyings {unique_u}; pass underlying explicitly.")

    if "expiry" in df.columns:
        unique_e = sorted({str(x) for x in df["expiry"].dropna().unique()})
        if expiry is not None:
            df = df[df["expiry"].astype(str) == str(expiry)]
        elif len(unique_e) > 1:
            raise ValueError(f"options_1m contains multiple expiries {unique_e}; pass expiry explicitly.")

    for _, row in df.iterrows():
        key = (int(row["ts"]), float(row["strike"]), str(row["opt_type"]).upper())
        if key in lookup:
            raise ValueError(f"Duplicate option bar detected for contract minute key={key}.")
        lookup[key] = row.to_dict()
    return lookup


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
    """Run causal next-bar Spot-signal option backtest with capital reservation.

    - Entry signals at bar ``t`` execute at the FIRST eligible bar strictly AFTER ``t``.
    - Required premium + slippage is checked against free cash before admitting a trade.
    - Missing exit bars retain ``pending_exit_reason`` and surface as ``unresolved_positions``.
    - ``real_coverage_pct`` is ``None`` when there are zero closed trades.
    - ``metrics.analyse`` errors propagate instead of being swallowed silently.
    """
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff)
    if capital <= 0 or lots < 1 or lot_size < 1:
        raise ValueError("capital, lots, and lot_size must be positive")

    qty = int(lots) * int(lot_size)
    slippage = float(slippage_ticks) * _TICK_SIZE
    spot_sorted = spot_1m.sort_values("ts", kind="mergesort").reset_index(drop=True)
    opt_map = _opt_bar_map(options_1m, underlying=underlying, expiry=expiry)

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
    rejected_signals: list[dict] = []
    unresolved_positions: list[dict] = []
    open_pos: dict | None = None
    pending_entry: dict | None = None
    equity_points: list[tuple[pd.Timestamp, float]] = []
    free_cash = float(capital)

    for _, srow in spot_sorted.iterrows():
        ts = int(srow["ts"])
        ist_time = _ts_to_ist_time(ts)

        # 1. Execute queued next-bar entry strictly AFTER its decision bar.
        if pending_entry is not None and open_pos is None and ts > pending_entry["decision_ts"]:
            sig = pending_entry["signal"]
            pending_entry = None
            obar = opt_map.get((ts, float(sig.strike), sig.side))
            if (
                obar is None
                or str(obar.get("fill_source")) != "REAL"
                or bool(obar.get("estimated"))
            ):
                rejected_signals.append(
                    {
                        "decision_ts": sig.ts,
                        "attempt_ts": ts,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "reason": "non_real_or_missing_option_bar",
                    }
                )
            else:
                fill_open = float(obar.get("open", obar["close"])) + slippage
                required_premium = fill_open * qty
                if required_premium > free_cash:
                    rejected_signals.append(
                        {
                            "decision_ts": sig.ts,
                            "attempt_ts": ts,
                            "strike": sig.strike,
                            "opt_type": sig.side,
                            "required_premium": round(required_premium, 2),
                            "free_cash": round(free_cash, 2),
                            "reason": "insufficient_capital",
                        }
                    )
                else:
                    free_cash -= required_premium
                    open_pos = {
                        "signal": sig,
                        "decision_ts": sig.ts,
                        "entry_ts": ts,
                        "entry_price": fill_open,
                        "last_mark": fill_open,
                        "reserved_cash": required_premium,
                        "entry_source": "REAL",
                        "pending_exit_reason": None,
                    }

        # 2. Check / retry exit for an open position.
        if open_pos is not None:
            sig = open_pos["signal"]
            obar_now = opt_map.get((ts, float(sig.strike), sig.side))
            if obar_now is not None:
                open_pos["last_mark"] = float(obar_now["close"])

            exit_reason = open_pos["pending_exit_reason"]
            if exit_reason is None:
                adverse = float(srow["low"]) if sig.direction == 1 else float(srow["high"])
                favorable = float(srow["close"])
                if sig.direction * (adverse - sig.stop_spot) <= 0:
                    exit_reason = "stop"
                elif sig.direction * (favorable - sig.target_spot) >= 0:
                    exit_reason = "target"
                elif ist_time >= t_exit:
                    exit_reason = "scheduled"
                if exit_reason is not None:
                    open_pos["pending_exit_reason"] = exit_reason

            if exit_reason is not None and obar_now is not None:
                exit_price = max(_TICK_SIZE, float(obar_now["close"]) - slippage)
                exit_source = str(obar_now["fill_source"])
                exit_estimated = bool(obar_now["estimated"]) or exit_source != "REAL"
                trade_day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                cost = round(
                    option_round_trip_cost(
                        open_pos["entry_price"],
                        exit_price,
                        qty,
                        trade_date=trade_day,
                    ),
                    2,
                )
                gross = round((exit_price - open_pos["entry_price"]) * qty, 2)
                net = round(gross - cost, 2)
                free_cash += open_pos["reserved_cash"] + net
                all_trades.append(
                    {
                        "decision_ts": open_pos["decision_ts"],
                        "entry_ts": open_pos["entry_ts"],
                        "exit_ts": ts,
                        "strike": sig.strike,
                        "opt_type": sig.side,
                        "qty": qty,
                        "entry_price": round(open_pos["entry_price"], 4),
                        "exit_price": round(exit_price, 4),
                        "gross_pnl": gross,
                        "cost": cost,
                        "net_pnl": net,
                        "exit_reason": exit_reason,
                        "entry_source": open_pos["entry_source"],
                        "exit_source": exit_source,
                        "estimated": exit_estimated,
                    }
                )
                open_pos = None

        # 3. Queue new signal strictly for the NEXT bar (no same-bar close entry).
        if open_pos is None and pending_entry is None and ts in signal_by_ts:
            pending_entry = {"decision_ts": ts, "signal": signal_by_ts[ts]}

        marked_equity = free_cash + (open_pos["last_mark"] * qty if open_pos is not None else 0.0)
        equity_points.append((pd.Timestamp(ts, unit="s", tz="UTC"), marked_equity))

    # Finding #2: never silently drop unresolved exposure at end of input.
    if open_pos is not None:
        sig = open_pos["signal"]
        unresolved_positions.append(
            {
                "decision_ts": open_pos["decision_ts"],
                "entry_ts": open_pos["entry_ts"],
                "strike": sig.strike,
                "opt_type": sig.side,
                "qty": qty,
                "entry_price": round(open_pos["entry_price"], 4),
                "pending_exit_reason": open_pos["pending_exit_reason"],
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
        # Do NOT swallow metrics.analyse errors silently!
        perf = metrics.analyse(eq, exchanges="NFO", trades=trades_df, opening_wealth=float(capital))

    return BacktestSummary(
        all_trades=all_trades,
        real_only_trades=real_only,
        real_coverage_pct=coverage,
        low_coverage=low_coverage,
        net_pnl=round(closing_wealth - float(capital), 4),
        opening_wealth=float(capital),
        closing_wealth=round(closing_wealth, 4),
        performance=perf,
        rejected_signals=rejected_signals,
        unresolved_positions=unresolved_positions,
        session_incomplete=session_incomplete,
    )
