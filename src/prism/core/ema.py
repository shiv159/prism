"""Pure Spot EMA-crossover strategy (second distinct strategy via core.indicators)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import numpy as np
import pandas as pd

from prism.core.decisions import IST as _IST, SpotSignal, ts_to_ist_time as _ts_to_ist_time, validate_cutoffs
from prism.core.indicators import ta
from prism.core.strike import resolve_option_strike


def evaluate_ema_crossover(
    bars_1m: pd.DataFrame,
    *,
    fast: int = 5,
    slow: int = 15,
    rr: float = 2.0,
    stop_pct: float = 0.002,
    exit_at: str = "15:05",
    square_off_cutoff: str = "15:10",
    step: int = 50,
    strike_offset: int = 0,
    session_grid: range | None = None,
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH",
) -> list[SpotSignal]:
    """Evaluate causal single-session EMA fast/slow crossover signals on Spot closes."""
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff, session_grid=session_grid)
    if fast < 1 or slow <= fast or rr <= 0 or stop_pct <= 0:
        raise ValueError("Require 1 <= fast < slow, rr > 0, and stop_pct > 0.")
    if bars_1m.empty or len(bars_1m) <= slow:
        return []

    ordered = bars_1m.sort_values("ts", kind="mergesort").reset_index(drop=True)
    ist_dates = {
        datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_IST).date()
        for ts in ordered["ts"]
    }
    if len(ist_dates) > 1:
        raise ValueError(
            f"evaluate_ema_crossover expects a single IST trading session, got {len(ist_dates)} dates."
        )

    closes = ordered["close"].to_numpy(dtype=float)
    fast_ema = np.asarray(ta.ema(closes, int(fast)), dtype=float)
    slow_ema = np.asarray(ta.ema(closes, int(slow)), dtype=float)

    signals: list[SpotSignal] = []
    for idx in range(int(slow), len(ordered)):
        ts = int(ordered.loc[idx, "ts"])
        if _ts_to_ist_time(ts) >= t_exit:
            break
        prev_diff = fast_ema[idx - 1] - slow_ema[idx - 1]
        curr_diff = fast_ema[idx] - slow_ema[idx]
        if prev_diff <= 0.0 and curr_diff > 0.0:
            direction = 1
            side: Literal["CE", "PE"] = "CE"
        elif prev_diff >= 0.0 and curr_diff < 0.0:
            direction = -1
            side = "PE"
        else:
            continue

        if side_filter != "BOTH" and side != side_filter:
            continue

        close = float(closes[idx])
        risk = max(1e-6, close * float(stop_pct))
        stop_spot = close - direction * risk
        target_spot = close + direction * float(rr) * risk
        strike = resolve_option_strike(close, step, side, strike_offset)
        signals.append(
            SpotSignal(
                ts=ts,
                direction=direction,
                side=side,
                strike=strike,
                decision_close=close,
                stop_spot=stop_spot,
                target_spot=target_spot,
                reason="ema_crossover",
            )
        )
    return signals
