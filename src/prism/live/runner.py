"""Live candle normalization, freshness, overlap merge, and silence supervision.

Session orchestration (``run_strategy_session``) is layered onto this module in Task 7.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
import math
from typing import Iterable

import pandas as pd

from prism.core.decisions import IST, MINUTE_SECONDS, ts_to_ist_date
from prism.live.bar_builder import CompletedBar

_SESSION_OPEN_IST = time(9, 15)


def normalize_history(
    frame: pd.DataFrame,
    *,
    now_ts: float | None = None,
    symbol: str = "NIFTY",
) -> list[dict]:
    """Normalize SDK history with timezone-aware index into validated closed 1m bar dicts."""
    if frame is None:
        raise ValueError("history frame is None")
    if frame.empty:
        return []
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError("history frame must have a timezone-aware DatetimeIndex")

    required = {"open", "high", "low", "close"}
    missing = required - {str(c).lower() for c in frame.columns}
    if missing:
        raise ValueError(f"history frame missing columns: {sorted(missing)}")

    col_map = {str(c).lower(): c for c in frame.columns}
    sym = str(symbol).upper()
    bars_by_ts: dict[int, dict] = {}

    for idx_val, row in frame.sort_index().iterrows():
        epoch_f = idx_val.tz_convert("UTC").timestamp()
        if not math.isfinite(epoch_f):
            raise ValueError("history timestamp is non-finite")
        bar_ts = int(epoch_f)
        if bar_ts % MINUTE_SECONDS != 0:
            raise ValueError(f"history bar timestamp must align to minute boundary, got {bar_ts}")
        if now_ts is not None and bar_ts + MINUTE_SECONDS > float(now_ts):
            # Exclude forming bar whose close has not elapsed yet.
            continue

        o = float(row[col_map["open"]])
        h = float(row[col_map["high"]])
        l = float(row[col_map["low"]])
        c = float(row[col_map["close"]])
        v = float(row[col_map["volume"]]) if "volume" in col_map else 0.0
        if not all(math.isfinite(x) for x in (o, h, l, c, v)):
            raise ValueError(f"history bar at {bar_ts} has non-finite OHLCV")
        if l <= 0.0 or v < 0.0 or h < max(o, c) or l > min(o, c):
            raise ValueError(f"history bar at {bar_ts} has invalid OHLCV")

        cand = {
            "symbol": sym,
            "ts": bar_ts,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "source": "backfill",
        }
        prev = bars_by_ts.get(bar_ts)
        if prev is not None and any(abs(prev[k] - cand[k]) > 1e-6 for k in ("open", "high", "low", "close")):
            raise ValueError(f"conflicting duplicate history bar at {bar_ts}")
        bars_by_ts[bar_ts] = cand

    return [bars_by_ts[ts] for ts in sorted(bars_by_ts)]


def validate_history_availability(
    bars: list[dict],
    *,
    session_date: str,
    now_ts: float,
    require_prior_session: bool = False,
) -> tuple[bool, str]:
    """Validate opening/prior-session history availability while allowing pre-open starts."""
    now_ist = datetime.fromtimestamp(float(now_ts), tz=timezone.utc).astimezone(IST)
    y, m, d = map(int, session_date.split("-"))
    open_ts = int(datetime(y, m, d, _SESSION_OPEN_IST.hour, _SESSION_OPEN_IST.minute, tzinfo=IST).timestamp())

    prior_bars = [b for b in bars if ts_to_ist_date(int(b["ts"])) < session_date]
    if require_prior_session and not prior_bars:
        return False, "missing_prior_session"

    if now_ist.date().isoformat() == session_date and now_ist.time() < _SESSION_OPEN_IST:
        return True, "pre_open"

    today_bars = [b for b in bars if ts_to_ist_date(int(b["ts"])) == session_date]
    if not today_bars:
        return False, "history_empty"
    ts_set = {int(b["ts"]) for b in today_bars}
    if open_ts not in ts_set:
        return False, "missing_opening_bar"
    return True, "ok"


def is_bar_fresh(bar_ts: int, *, now_ts: float, max_age_seconds: float = 5.0) -> bool:
    """Return True iff ``bar_ts`` is a valid closed minute with close age in ``[0, max_age_seconds]``."""
    if isinstance(bar_ts, bool) or not isinstance(bar_ts, int):
        return False
    if bar_ts <= 0 or bar_ts % MINUTE_SECONDS != 0:
        return False
    if not math.isfinite(float(now_ts)) or max_age_seconds < 0.0:
        return False
    close_ts = bar_ts + MINUTE_SECONDS
    age = float(now_ts) - float(close_ts)
    return 0.0 <= age <= float(max_age_seconds)


def merge_history_and_closed(
    history_bars: Iterable[dict],
    newly_closed: Iterable[CompletedBar],
    *,
    tol: float = 1e-6,
) -> tuple[list[dict], list[int]]:
    """Merge history and buffered live closes by timestamp, returning ``(ordered_bars, conflict_ts)``."""
    merged: dict[int, dict] = {}
    conflicts: list[int] = []

    for b in history_bars:
        ts = int(b["ts"])
        merged[ts] = dict(b)

    for cb in newly_closed:
        ts = int(cb.ts)
        cand = {
            "symbol": cb.symbol,
            "ts": ts,
            "open": float(cb.open),
            "high": float(cb.high),
            "low": float(cb.low),
            "close": float(cb.close),
            "volume": float(cb.volume),
            "source": cb.source,
        }
        prev = merged.get(ts)
        if prev is not None:
            if any(abs(float(prev[k]) - cand[k]) > tol for k in ("open", "high", "low", "close")):
                conflicts.append(ts)
            continue
        merged[ts] = cand

    return [merged[ts] for ts in sorted(merged)], sorted(set(conflicts))


class FeedSilenceWatchdog:
    """Independent timer-based silence detector (triggers even with zero incoming ticks)."""

    def __init__(self, *, max_silence_seconds: float = 180.0, started_ts: float) -> None:
        if max_silence_seconds <= 0.0:
            raise ValueError("max_silence_seconds must be positive")
        self.max_silence_seconds = float(max_silence_seconds)
        self.last_tick_ts = float(started_ts)

    def record_tick(self, now_ts: float) -> None:
        ts = float(now_ts)
        if ts > self.last_tick_ts:
            self.last_tick_ts = ts

    def silence_seconds(self, now_ts: float) -> float:
        return max(0.0, float(now_ts) - self.last_tick_ts)

    def is_silent(self, now_ts: float) -> bool:
        return self.silence_seconds(now_ts) >= self.max_silence_seconds


__all__ = [
    "FeedSilenceWatchdog",
    "is_bar_fresh",
    "merge_history_and_closed",
    "normalize_history",
    "validate_history_availability",
]
