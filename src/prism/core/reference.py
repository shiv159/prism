"""Sole importer of ``openalgo.backtest.{reference,costs,calendar,resample}``."""

from __future__ import annotations

import pandas as pd
from openalgo.backtest import calendar, costs, reference, resample

DEFAULT_BROKERAGE = costs.flat(20)


def option_round_trip_cost(
    entry_price: float,
    exit_price: float,
    quantity: int,
    *,
    trade_date: str | None = None,
    brokerage=DEFAULT_BROKERAGE,
) -> float:
    """Compute statutory + flat-20 brokerage costs via OpenAlgo's contract-note model."""
    entry_side = "BUY"
    exit_side = "SELL"
    raw = pd.DataFrame(
        [
            {"side": entry_side, "price": float(entry_price), "quantity": int(quantity), "segment": "NFO_OPT"},
            {"side": exit_side, "price": float(exit_price), "quantity": int(quantity), "segment": "NFO_OPT"},
        ]
    )
    if trade_date is not None:
        raw["date"] = trade_date
    try:
        accrued = costs.trade_costs(raw, brokerage=brokerage, rounding="contract_note")
        noted = costs.contract_note(accrued)
        for col in ("total", "total_cost"):
            if col in noted.columns:
                return float(noted[col].sum())
    except Exception:
        pass
    # Deterministic per-leg fallback via public costs.trade_cost
    c_in = costs.trade_cost(
        entry_side,
        float(entry_price),
        quantity=int(quantity),
        date=trade_date,
        segment="NFO_OPT",
        brokerage=brokerage,
    )
    c_out = costs.trade_cost(
        exit_side,
        float(exit_price),
        quantity=int(quantity),
        date=trade_date,
        segment="NFO_OPT",
        brokerage=brokerage,
    )
    return float(c_in.total + c_out.total)


__all__ = [
    "DEFAULT_BROKERAGE",
    "calendar",
    "costs",
    "option_round_trip_cost",
    "reference",
    "resample",
]
