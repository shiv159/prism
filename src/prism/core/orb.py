"""Pure zero-I/O Spot ORB decision rules with enforced square-off cutoffs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import pandas as pd

from .decisions import (
    _IST,
    MAX_EXIT_AT,
    MAX_SQUARE_OFF_CUTOFF,
    SpotSignal,
    parse_hhmm as _parse_hhmm,
    ts_to_ist_time as _ts_to_ist_time,
    validate_cutoffs,
)
from .strike import resolve_option_strike


def evaluate_orb(
    bars_1m: pd.DataFrame,
    *,
    range_minutes: int = 15,
    rr: float = 2.0,
    exit_at: str = "15:05",
    square_off_cutoff: str = "15:10",
    latch: str | None = None,
    step: int = 50,
    strike_offset: int = 0,
    session_grid: range | None = None,
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH",
) -> list[SpotSignal]:
    """Evaluate causal Spot Opening Range Breakout signals on UTC-epoch 1m bars."""
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff, session_grid=session_grid)
    if range_minutes < 1 or rr <= 0:
        raise ValueError("range_minutes must be >= 1 and rr must be > 0")
    if bars_1m.empty or len(bars_1m) <= range_minutes:
        return []

    ordered = bars_1m.sort_values("ts", kind="mergesort").reset_index(drop=True)
    ist_dates = {
        datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_IST).date()
        for ts in ordered["ts"]
    }
    if len(ist_dates) > 1:
        raise ValueError(
            f"evaluate_orb expects a single IST trading session, got {len(ist_dates)} dates."
        )
    opening = ordered.iloc[:range_minutes]
    or_high = float(opening["high"].max())
    or_low = float(opening["low"].min())

    current_latch = latch
    signals: list[SpotSignal] = []

    for idx in range(range_minutes, len(ordered)):
        row = ordered.iloc[idx]
        ts = int(row["ts"])
        if _ts_to_ist_time(ts) >= t_exit:
            break
        close = float(row["close"])
        if or_low <= close <= or_high:
            current_latch = None
            continue
        direction = 1 if close > or_high else -1
        side: Literal["CE", "PE"] = "CE" if direction == 1 else "PE"
        if current_latch == side:
            continue
        if side_filter != "BOTH" and side != side_filter:
            continue
        stop = or_low if direction == 1 else or_high
        risk = max(1e-6, abs(close - stop))
        target = close + direction * float(rr) * risk
        strike = resolve_option_strike(close, step, side, strike_offset)
        signals.append(
            SpotSignal(
                ts=ts,
                direction=direction,
                side=side,
                strike=strike,
                decision_close=close,
                stop_spot=stop,
                target_spot=target,
            )
        )
        current_latch = side

    return signals
