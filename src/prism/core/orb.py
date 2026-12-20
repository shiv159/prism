"""Pure zero-I/O Spot ORB decision rules with enforced square-off cutoffs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Literal

import pandas as pd

from .strike import resolve_option_strike

_IST = timezone(timedelta(hours=5, minutes=30))
MAX_EXIT_AT = time(15, 5)
MAX_SQUARE_OFF_CUTOFF = time(15, 10)


@dataclass(frozen=True)
class SpotSignal:
    ts: int
    direction: int
    side: Literal["CE", "PE"]
    strike: int
    decision_close: float
    stop_spot: float
    target_spot: float
    reason: str = "orb_breakout"


def _parse_hhmm(value: str, label: str) -> time:
    try:
        parsed = datetime.strptime(value, "%H:%M").time()
    except ValueError as exc:
        raise ValueError(f"{label} must be HH:MM, got {value!r}") from exc
    return parsed


def validate_cutoffs(exit_at: str, square_off_cutoff: str) -> tuple[time, time]:
    t_exit = _parse_hhmm(exit_at, "exit_at")
    t_cutoff = _parse_hhmm(square_off_cutoff, "square_off_cutoff")
    if t_exit > MAX_EXIT_AT:
        raise ValueError(f"exit_at must be <= 15:05 IST (got {exit_at})")
    if t_cutoff > MAX_SQUARE_OFF_CUTOFF:
        raise ValueError(f"square_off_cutoff must be <= 15:10 IST (got {square_off_cutoff})")
    if t_exit > t_cutoff:
        raise ValueError(f"exit_at ({exit_at}) must not exceed square_off_cutoff ({square_off_cutoff})")
    return t_exit, t_cutoff


def _ts_to_ist_time(ts: int) -> time:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_IST).time()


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
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH",
) -> list[SpotSignal]:
    """Evaluate causal Spot Opening Range Breakout signals on UTC-epoch 1m bars."""
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff)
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
