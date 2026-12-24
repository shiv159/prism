"""Normalize completed one-minute candles from broker history."""

import math

import pandas as pd

from prism.core.decisions import MINUTE_SECONDS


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
        if epoch_f % MINUTE_SECONDS != 0:
            raise ValueError(f"history bar timestamp must align to minute boundary, got {bar_ts}")
        if now_ts is not None and bar_ts + MINUTE_SECONDS > float(now_ts):
            # Exclude forming bar whose close has not elapsed yet.
            continue

        o = float(row[col_map["open"]])
        h = float(row[col_map["high"]])
        low = float(row[col_map["low"]])
        c = float(row[col_map["close"]])
        v = float(row[col_map["volume"]]) if "volume" in col_map else 0.0
        if not all(math.isfinite(x) for x in (o, h, low, c, v)):
            raise ValueError(f"history bar at {bar_ts} has non-finite OHLCV")
        if low <= 0.0 or v < 0.0 or h < max(o, c) or low > min(o, c):
            raise ValueError(f"history bar at {bar_ts} has invalid OHLCV")

        cand = {
            "symbol": sym,
            "ts": bar_ts,
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "volume": v,
            "source": "backfill",
        }
        prev = bars_by_ts.get(bar_ts)
        if prev is not None and any(abs(prev[k] - cand[k]) > 1e-6 for k in ("open", "high", "low", "close")):
            raise ValueError(f"conflicting duplicate history bar at {bar_ts}")
        bars_by_ts[bar_ts] = cand

    return [bars_by_ts[ts] for ts in sorted(bars_by_ts)]
