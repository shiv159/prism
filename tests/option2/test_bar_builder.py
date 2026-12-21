"""Tests for tick-to-1m bar builder with receipt timestamps, gap/conflict checks, and late-start backfill."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from prism.live.bar_builder import CompletedBar, MinuteBarBuilder

IST = timezone(timedelta(hours=5, minutes=30))


def _ts(hour: int, minute: int, second: int = 0, day: str = "2026-03-09") -> float:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, minute, second, tzinfo=IST).timestamp()


def test_emits_completed_bar_only_on_minute_rollover_and_retains_receipt_ts() -> None:
    builder = MinuteBarBuilder()
    # 09:30:05 and 09:30:40 stay inside the forming 09:30 bar.
    assert builder.on_tick("NIFTY", 25000.0, _ts(9, 30, 5), receipt_ts=_ts(9, 30, 6)) == []
    assert builder.on_tick("NIFTY", 25010.0, _ts(9, 30, 40), receipt_ts=_ts(9, 30, 41)) == []
    assert builder.on_tick("NIFTY", 24995.0, _ts(9, 30, 55), receipt_ts=_ts(9, 30, 56)) == []

    # First tick in 09:31 closes 09:30!
    closed = builder.on_tick("NIFTY", 25005.0, _ts(9, 31, 1), receipt_ts=_ts(9, 31, 2))
    assert len(closed) == 1
    b = closed[0]
    assert isinstance(b, CompletedBar)
    assert b.symbol == "NIFTY"
    assert b.ts == int(_ts(9, 30, 0))
    assert (b.open, b.high, b.low, b.close) == (25000.0, 25010.0, 24995.0, 24995.0)
    assert b.first_receipt_ts == _ts(9, 30, 6)
    assert b.last_receipt_ts == _ts(9, 30, 56)


def test_deduplicates_ticks_and_ignores_stale_past_minute_ticks() -> None:
    builder = MinuteBarBuilder()
    builder.on_tick("NIFTY", 25000.0, _ts(9, 30, 5), receipt_ts=_ts(9, 30, 5))
    # Exact duplicate tick is ignored.
    assert builder.on_tick("NIFTY", 25000.0, _ts(9, 30, 5), receipt_ts=_ts(9, 30, 6)) == []
    builder.on_tick("NIFTY", 25005.0, _ts(9, 31, 1), receipt_ts=_ts(9, 31, 1))
    # Late tick belonging to already-closed 09:30 minute is discarded and counted.
    assert builder.on_tick("NIFTY", 24900.0, _ts(9, 30, 50), receipt_ts=_ts(9, 31, 5)) == []
    assert builder.late_ticks_ignored == 1
    assert builder.duplicate_ticks_ignored == 1


def test_late_start_1100_backfill_merges_detects_gaps_conflicts_and_skips_old_signals() -> None:
    builder = MinuteBarBuilder()
    # Buffer live ticks arriving at 11:00:05 while history backfill loads.
    builder.buffer_tick("NIFTY", 25100.0, _ts(11, 0, 5), receipt_ts=_ts(11, 0, 6))

    # Completed bars from 09:15..10:59 (intentionally drop 10:00 to verify gap detection).
    backfill = []
    start = int(_ts(9, 15))
    for i in range(105):  # 09:15..10:59
        bar_ts = start + i * 60
        if i == 45:  # 10:00 missing
            continue
        backfill.append(
            {
                "symbol": "NIFTY",
                "ts": bar_ts,
                "open": 25000.0 + i,
                "high": 25002.0 + i,
                "low": 24998.0 + i,
                "close": 25001.0 + i,
                "volume": 100.0,
            }
        )
    # Also inject one conflicting duplicate for 09:30.
    backfill.append(
        {
            "symbol": "NIFTY",
            "ts": int(_ts(9, 30)),
            "open": 25999.0,
            "high": 25999.0,
            "low": 25999.0,
            "close": 25999.0,
            "volume": 100.0,
        }
    )

    report = builder.apply_backfill("NIFTY", backfill, now_ts=_ts(11, 0, 10))
    assert report["live_watermark_ts"] == int(_ts(10, 59))
    assert report["backfilled_bars"] == 104
    assert int(_ts(10, 0)) in report["missing_bars"]
    assert int(_ts(9, 30)) in report["conflicting_bars"]
    # Buffered 11:00 tick stays in forming bar, NOT emitted as completed yet.
    assert report["newly_closed_bars"] == []
    # History contains 09:15..10:59 with no live signal emission for 09:30.
    hist = builder.history_frame("NIFTY")
    assert int(hist["ts"].min()) == int(_ts(9, 15))
    assert int(hist["ts"].max()) == int(_ts(10, 59))
    assert builder.is_live_emittable(int(_ts(9, 30))) is False
    assert builder.is_live_emittable(int(_ts(11, 0))) is True
