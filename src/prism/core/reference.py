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
    accrued = costs.trade_costs(
        ["BUY", "SELL"],
        [float(entry_price), float(exit_price)],
        [int(quantity), int(quantity)],
        date=trade_date,
        segment="NFO_OPT",
        brokerage=brokerage,
        rounding="contract_note",
    )
    noted = costs.contract_note(accrued)
    return float(noted["total"].sum())


__all__ = [
    "DEFAULT_BROKERAGE",
    "calendar",
    "costs",
    "option_round_trip_cost",
    "reference",
    "resample",
]
