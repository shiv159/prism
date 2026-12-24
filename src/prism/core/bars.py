"""Tick-to-1m bar builder with receipt timestamps, deduplication, and late-start backfill."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Iterable

import pandas as pd

from prism.core.decisions import MINUTE_SECONDS, ts_to_ist_date


@dataclass(frozen=True)
class CompletedBar:
    symbol: str
    ts: int  # UTC epoch minute open
    open: float
    high: float
    low: float
    close: float
    volume: float
    first_receipt_ts: float
    last_receipt_ts: float
    tick_count: int
    source: str = "live"


@dataclass
class _FormingBar:
    symbol: str
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    first_receipt_ts: float
    last_receipt_ts: float
    tick_count: int


def _minute_open(ts: float) -> int:
    return (int(ts) // MINUTE_SECONDS) * MINUTE_SECONDS


def _bars_differ(a: dict, b: dict, *, tol: float = 1e-6) -> bool:
    for col in ("open", "high", "low", "close"):
        if abs(float(a[col]) - float(b[col])) > tol:
            return True
    return False


class MinuteBarBuilder:
    """Normalize live ticks into completed 1-minute UTC-epoch bars without lookahead."""

    def __init__(self) -> None:
        self._forming: dict[str, _FormingBar] = {}
        self._history: dict[str, dict[int, dict]] = {}
        self._seen_ticks: set[tuple[str, float, float, float]] = set()
        self._buffered: dict[str, list[tuple[float, float, float, float]]] = {}
        self._backfill_boundary_ts: dict[str, int] = {}
        self._last_closed_ts: dict[str, int] = {}
        self._emitted_bars: dict[str, set[int]] = {}
        self._live_watermark_ts: dict[str, int] = {}
        self.late_ticks_ignored: int = 0
        self.duplicate_ticks_ignored: int = 0
        self.duplicate_bars_ignored: int = 0
        self.conflicting_bars: list[tuple[str, int]] = []
        self.missing_bars: list[tuple[str, int]] = []

    def buffer_tick(
        self,
        symbol: str,
        price: float,
        ts: float,
        *,
        volume: float = 0.0,
        receipt_ts: float | None = None,
    ) -> None:
        """Buffer incoming live ticks while historical backfill is loading."""
        sym = str(symbol).upper()
        r_ts = float(ts) if receipt_ts is None else float(receipt_ts)
        self._buffered.setdefault(sym, []).append((float(price), float(ts), float(volume), r_ts))

    def on_tick(
        self,
        symbol: str,
        price: float,
        ts: float,
        *,
        volume: float = 0.0,
        receipt_ts: float | None = None,
    ) -> list[CompletedBar]:
        """Ingest one tick and return any bars that rolled over and closed."""
        sym = str(symbol).upper()
        px = float(price)
        t_val = float(ts)
        vol = float(volume)
        r_ts = t_val if receipt_ts is None else float(receipt_ts)
        if not math.isfinite(px) or px <= 0.0:
            raise ValueError(f"Tick price must be positive and finite for {sym}, got {price!r}")
        if not math.isfinite(t_val) or not math.isfinite(vol) or vol < 0.0 or not math.isfinite(r_ts):
            raise ValueError(f"Tick timestamp/volume must be finite for {sym}")

        tick_key = (sym, px, t_val, vol)
        if tick_key in self._seen_ticks:
            self.duplicate_ticks_ignored += 1
            return []
        self._seen_ticks.add(tick_key)

        bar_ts = _minute_open(t_val)
        bf_wm = self._backfill_boundary_ts.get(sym)
        lc_wm = self._last_closed_ts.get(sym)
        closed_floor = max(x for x in (bf_wm, lc_wm) if x is not None) if (bf_wm is not None or lc_wm is not None) else None
        if closed_floor is not None and bar_ts <= closed_floor:
            self.late_ticks_ignored += 1
            return []

        closed: list[CompletedBar] = []
        cur = self._forming.get(sym)
        if cur is not None and bar_ts < cur.ts:
            self.late_ticks_ignored += 1
            return []

        if cur is not None and bar_ts > cur.ts:
            finished = self._finish(sym)
            if cur.ts + MINUTE_SECONDS < bar_ts:
                missing_ts = cur.ts + MINUTE_SECONDS
                while missing_ts < bar_ts:
                    self.missing_bars.append((sym, missing_ts))
                    missing_ts += MINUTE_SECONDS
            closed.append(finished)
            cur = None

        if cur is None:
            self._forming[sym] = _FormingBar(
                symbol=sym,
                ts=bar_ts,
                open=px,
                high=px,
                low=px,
                close=px,
                volume=vol,
                first_receipt_ts=r_ts,
                last_receipt_ts=r_ts,
                tick_count=1,
            )
        else:
            cur.high = max(cur.high, px)
            cur.low = min(cur.low, px)
            cur.close = px
            cur.volume += vol
            cur.last_receipt_ts = max(cur.last_receipt_ts, r_ts)
            cur.tick_count += 1

        return closed

    def close_through(self, minute: int) -> list[CompletedBar]:
        """Seal observed option candles when the Spot clock crosses their boundary."""
        return [self._finish(sym) for sym, cur in list(self._forming.items()) if cur.ts <= minute]

    def _finish(self, sym: str) -> CompletedBar:
        cur = self._forming.pop(sym)
        finished = CompletedBar(
            symbol=sym,
            ts=cur.ts,
            open=cur.open,
            high=cur.high,
            low=cur.low,
            close=cur.close,
            volume=cur.volume,
            first_receipt_ts=cur.first_receipt_ts,
            last_receipt_ts=cur.last_receipt_ts,
            tick_count=cur.tick_count,
            source="live",
        )
        self._record_bar(
            sym,
            {
                "ts": finished.ts,
                "open": finished.open,
                "high": finished.high,
                "low": finished.low,
                "close": finished.close,
                "volume": finished.volume,
                "source": "live",
            },
        )
        self._last_closed_ts[sym] = max(self._last_closed_ts.get(sym, -1), cur.ts)
        return finished

    def _record_bar(self, sym: str, bar: dict) -> bool:
        """Store completed bar; detect duplicates and OHLC conflicts. Returns True if newly stored."""
        ts = int(bar["ts"])
        store = self._history.setdefault(sym, {})
        existing = store.get(ts)
        if existing is not None:
            if _bars_differ(existing, bar):
                self.conflicting_bars.append((sym, ts))
            else:
                self.duplicate_bars_ignored += 1
            return False
        store[ts] = dict(bar)
        return True

    def apply_backfill(
        self,
        symbol: str,
        backfill_bars: Iterable[dict],
        *,
        now_ts: float,
    ) -> dict:
        """Merge completed historical bars up to `minute_open(now_ts) - 60` and drain buffered ticks.

        Advances the live watermark so backfilled historical bars can rebuild indicators
        without ever emitting old signals as new live orders.
        """
        sym = str(symbol).upper()
        last_completed_allowed = _minute_open(now_ts) - MINUTE_SECONDS
        stored = 0
        conflicts: list[int] = []
        conflict_start = len(self.conflicting_bars)

        for raw in backfill_bars:
            bar_ts = int(raw["ts"])
            if bar_ts > last_completed_allowed:
                continue
            normalized = {
                "ts": bar_ts,
                "open": float(raw["open"]),
                "high": float(raw["high"]),
                "low": float(raw["low"]),
                "close": float(raw["close"]),
                "volume": float(raw.get("volume", 0.0)),
                "source": str(raw.get("source", "backfill")),
            }
            if self._record_bar(sym, normalized):
                stored += 1

        for c_sym, c_ts in self.conflicting_bars[conflict_start:]:
            if c_sym == sym:
                conflicts.append(c_ts)

        hist = self._history.get(sym, {})
        missing: list[int] = []
        if hist:
            by_day: dict[str, list[int]] = {}
            for bar_ts in sorted(hist):
                by_day.setdefault(ts_to_ist_date(bar_ts), []).append(bar_ts)
            for day_ts_list in by_day.values():
                cursor = day_ts_list[0]
                end_ts = day_ts_list[-1]
                present = set(day_ts_list)
                while cursor <= end_ts:
                    if cursor not in present:
                        missing.append(cursor)
                        self.missing_bars.append((sym, cursor))
                    cursor += MINUTE_SECONDS
            max_ts = max(hist)
            self._backfill_boundary_ts[sym] = max(self._backfill_boundary_ts.get(sym, -1), max_ts)
            self._live_watermark_ts[sym] = self._backfill_boundary_ts[sym]

        newly_closed: list[CompletedBar] = []
        buffered = self._buffered.pop(sym, [])
        for px, t_val, vol, r_ts in sorted(buffered, key=lambda x: x[1]):
            newly_closed.extend(self.on_tick(sym, px, t_val, volume=vol, receipt_ts=r_ts))

        return {
            "symbol": sym,
            "backfilled_bars": stored,
            "live_watermark_ts": self._backfill_boundary_ts.get(sym),
            "missing_bars": missing,
            "conflicting_bars": conflicts,
            "newly_closed_bars": newly_closed,
        }

    def mark_emitted(self, symbol: str, bar_ts: int) -> bool:
        """Record a live completed bar as emitted; returns False if historical or already emitted."""
        sym = str(symbol).upper()
        ts = int(bar_ts)
        if not self.is_live_emittable(ts, symbol=sym):
            return False
        self._emitted_bars.setdefault(sym, set()).add(ts)
        return True

    def is_live_emittable(self, bar_ts: int, *, symbol: str | None = None) -> bool:
        """Return False for historical backfill bars or bars already emitted once.

        Never compares against ``_last_closed_ts`` so newly closed live bars remain
        emittable until explicitly marked emitted.
        """
        ts = int(bar_ts)
        if symbol is not None:
            sym = symbol.upper()
            wm = self._backfill_boundary_ts.get(sym)
            if wm is not None and ts <= wm:
                return False
            return ts not in self._emitted_bars.get(sym, set())
        if self._backfill_boundary_ts:
            max_wm = max(self._backfill_boundary_ts.values())
            if ts <= max_wm:
                return False
        return all(ts not in emitted for emitted in self._emitted_bars.values())

    def has_gap_or_conflict(self, symbol: str | None = None) -> bool:
        """Return True once any intraday gap or OHLC conflict has been observed."""
        if symbol is None:
            return bool(self.missing_bars or self.conflicting_bars)
        sym = str(symbol).upper()
        return any(s == sym for s, _ in self.missing_bars) or any(
            s == sym for s, _ in self.conflicting_bars
        )

    def history_frame(self, symbol: str) -> pd.DataFrame:
        """Return ordered completed bars as a DataFrame ready for pure strategy evaluators."""
        sym = str(symbol).upper()
        hist = self._history.get(sym, {})
        if not hist:
            return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
        rows = [hist[ts] for ts in sorted(hist)]
        return pd.DataFrame(rows)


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

def normalize_ws_tick(msg: dict) -> dict:
    """Normalize OpenAlgo WebSocket LTP ticks (ISO-8601 UTC strings or int epoch timestamps)."""
    inner = msg.get("data") if isinstance(msg.get("data"), dict) else msg
    symbol = inner.get("symbol") or msg.get("symbol")
    exchange = inner.get("exchange") or msg.get("exchange")
    ltp_raw = inner.get("ltp") if inner.get("ltp") is not None else msg.get("ltp")
    ts_raw = inner.get("timestamp") if inner.get("timestamp") is not None else msg.get("timestamp")
    if symbol is None or ltp_raw is None or ts_raw is None:
        raise ValueError("WebSocket tick missing required symbol, ltp, or timestamp field")

    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
        ts_epoch = float(ts_raw)
        if ts_epoch > 1e11:
            # Normalize epoch milliseconds once at the feed boundary.
            ts_epoch /= 1000.0
    elif isinstance(ts_raw, str):
        parsed = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        ts_epoch = parsed.timestamp()
    else:
        raise ValueError(f"Unsupported tick timestamp type: {type(ts_raw).__name__}")

    return {
        "symbol": str(symbol),
        "exchange": str(exchange) if exchange is not None else "",
        "ltp": float(ltp_raw),
        "ts": ts_epoch,
    }
