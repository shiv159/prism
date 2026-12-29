"""Calculation-only equivalent of the built-in 5/15 NIFTY EMA rule."""

from datetime import datetime, timedelta, timezone

from openalgo import ta

STRATEGY = {"id": "ema_tunable", "version": "1.0"}
PARAMS = {"fast": 5, "slow": 15}
RMS = {"strike": "ATM", "exit_at": "15:05"}


def calculate_signals(df):
    if not 0 < PARAMS["fast"] < PARAMS["slow"]:
        raise ValueError("Require 0 < fast < slow")
    if len(df) <= PARAMS["slow"]:
        return None
    ist = timezone(timedelta(hours=5, minutes=30))
    if (
        datetime.fromtimestamp(int(df.ts.iloc[-1]), ist).strftime("%H:%M")
        >= RMS["exit_at"]
    ):
        return None
    prices = df.close.to_numpy(dtype=float)
    spread = ta.ema(prices, PARAMS["fast"]) - ta.ema(prices, PARAMS["slow"])
    if spread[-2] <= 0 < spread[-1]:
        return "CE"
    if spread[-2] >= 0 > spread[-1]:
        return "PE"
    return None
