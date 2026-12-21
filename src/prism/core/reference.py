"""Sole importer of ``openalgo.backtest.{reference,costs,calendar,resample}``."""

from __future__ import annotations

import pandas as pd
from openalgo.backtest import calendar, costs, reference, resample


def strategy_brokerage(strategy):
    return costs.flat(getattr(strategy, "brokerage_per_order", 20))


DEFAULT_BROKERAGE = costs.flat(20)


def option_round_trip_cost_breakdown(
    entry_price: float,
    exit_price: float,
    quantity: int,
    *,
    trade_date: str | None = None,
    brokerage=DEFAULT_BROKERAGE,
) -> dict[str, float]:
    """Return brokerage, statutory_charges, and total round-trip costs via contract_note."""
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
    total = float(noted["total"].sum())
    brok = (
        float(noted["brokerage"].sum())
        if "brokerage" in noted.columns
        else float(accrued["brokerage"].sum())
    )
    statutory = max(0.0, total - brok)
    return {
        "brokerage": brok,
        "statutory_charges": statutory,
        "total": total,
    }


def option_entry_cost(
    entry_price: float,
    quantity: int,
    *,
    trade_date: str | None = None,
    brokerage=DEFAULT_BROKERAGE,
) -> float:
    """Estimate buy-side entry fees conservatively for pre-trade cash reservation."""
    accrued = costs.trade_costs(
        ["BUY"],
        [float(entry_price)],
        [int(quantity)],
        date=trade_date,
        segment="NFO_OPT",
        brokerage=brokerage,
        rounding="contract_note",
    )
    noted = costs.contract_note(accrued)
    return round(max(float(accrued["total"].sum()), float(noted["total"].sum())), 2)


def option_round_trip_cost(
    entry_price: float,
    exit_price: float,
    quantity: int,
    *,
    trade_date: str | None = None,
    brokerage=DEFAULT_BROKERAGE,
) -> float:
    """Compute statutory + flat-20 brokerage costs via OpenAlgo's contract-note model."""
    return option_round_trip_cost_breakdown(
        entry_price,
        exit_price,
        quantity,
        trade_date=trade_date,
        brokerage=brokerage,
    )["total"]


def compare_contract_note_grouping(
    trades: list[tuple[float, float, int]],
    *,
    trade_date: str | None = None,
    brokerage=DEFAULT_BROKERAGE,
) -> dict[str, float]:
    """Compare individual per-trade contract-note totals vs one combined daily contract note.

    Surfaces the grouping delta explicitly without silently choosing the lower value.
    """
    if not trades:
        return {"per_trade_sum": 0.0, "combined_note": 0.0, "delta": 0.0}
    per_trade_sum = round(
        sum(
            option_round_trip_cost_breakdown(e, x, q, trade_date=trade_date, brokerage=brokerage)["total"]
            for e, x, q in trades
        ),
        2,
    )
    sides: list[str] = []
    prices: list[float] = []
    qtys: list[int] = []
    for e, x, q in trades:
        sides.extend(["BUY", "SELL"])
        prices.extend([float(e), float(x)])
        qtys.extend([int(q), int(q)])
    accrued = costs.trade_costs(
        sides,
        prices,
        qtys,
        date=trade_date,
        segment="NFO_OPT",
        brokerage=brokerage,
        rounding="contract_note",
    )
    noted = costs.contract_note(accrued)
    combined_note = round(float(noted["total"].sum()), 2)
    return {
        "per_trade_sum": per_trade_sum,
        "combined_note": combined_note,
        "delta": round(per_trade_sum - combined_note, 2),
    }


__all__ = [
    "DEFAULT_BROKERAGE",
    "calendar",
    "compare_contract_note_grouping",
    "costs",
    "option_entry_cost",
    "option_round_trip_cost",
    "option_round_trip_cost_breakdown",
    "reference",
    "resample",
]
