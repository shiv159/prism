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


def test_two_live_closes() -> None:
    builder = MinuteBarBuilder()
    # Two consecutive completed live minutes (09:30 and 09:31) must both reach consumer exactly once.
    builder.on_tick("NIFTY", 25000.0, _ts(9, 30, 10), receipt_ts=_ts(9, 30, 10))
    c1 = builder.on_tick("NIFTY", 25010.0, _ts(9, 31, 1), receipt_ts=_ts(9, 31, 1))
    assert len(c1) == 1 and c1[0].ts == int(_ts(9, 30))
    assert builder.is_live_emittable(c1[0].ts, symbol="NIFTY") is True
    assert builder.mark_emitted("NIFTY", c1[0].ts) is True
    assert builder.is_live_emittable(c1[0].ts, symbol="NIFTY") is False
    assert builder.mark_emitted("NIFTY", c1[0].ts) is False

    c2 = builder.on_tick("NIFTY", 25020.0, _ts(9, 32, 1), receipt_ts=_ts(9, 32, 1))
    assert len(c2) == 1 and c2[0].ts == int(_ts(9, 31))
    assert builder.is_live_emittable(c2[0].ts, symbol="NIFTY") is True
    assert builder.mark_emitted("NIFTY", c2[0].ts) is True
    assert builder.is_live_emittable(c2[0].ts, symbol="NIFTY") is False


def test_history_overlap_once() -> None:
    import pandas as pd
    from prism.live.runner import is_bar_fresh, merge_history_and_closed, normalize_history

    # Subscribe before history fetch: buffer ticks covering 09:59 (closes during startup!) and 10:00.
    builder = MinuteBarBuilder()
    builder.buffer_tick("NIFTY", 25050.0, _ts(9, 59, 20), receipt_ts=_ts(9, 59, 20))
    builder.buffer_tick("NIFTY", 25055.0, _ts(10, 0, 2), receipt_ts=_ts(10, 0, 2))

    # SDK history frame with timezone-aware index includes 09:58, overlapping 09:59, AND a forming 10:00 bar!
    idx = pd.to_datetime(
        ["2026-03-09 09:58:00+05:30", "2026-03-09 09:59:00+05:30", "2026-03-09 10:00:00+05:30"]
    )
    frame = pd.DataFrame(
        {
            "open": [25040.0, 25050.0, 25055.0],
            "high": [25045.0, 25052.0, 25060.0],
            "low": [25038.0, 25048.0, 25054.0],
            "close": [25044.0, 25050.0, 25058.0],
            "volume": [10.0, 10.0, 5.0],
        },
        index=idx,
    )
    hist_bars = normalize_history(frame, now_ts=_ts(10, 0, 3))
    # Forming 10:00 bar MUST be excluded!
    assert [b["ts"] for b in hist_bars] == [int(_ts(9, 58)), int(_ts(9, 59))]

    report = builder.apply_backfill("NIFTY", hist_bars, now_ts=_ts(10, 0, 3))
    merged, conflicts = merge_history_and_closed(hist_bars, report["newly_closed_bars"])
    assert conflicts == []
    # 09:59 appears strictly once!
    ts_list = [b["ts"] for b in merged]
    assert ts_list.count(int(_ts(9, 59))) == 1
    assert builder.is_live_emittable(int(_ts(9, 59)), symbol="NIFTY") is False

    # Freshness: max 5s since candle close; rejects future and stale bars.
    assert is_bar_fresh(int(_ts(9, 59)), now_ts=_ts(10, 0, 3), max_age_seconds=5.0) is True
    assert is_bar_fresh(int(_ts(9, 59)), now_ts=_ts(10, 0, 6), max_age_seconds=5.0) is False
    assert is_bar_fresh(int(_ts(10, 0)), now_ts=_ts(10, 0, 3), max_age_seconds=5.0) is False
    assert is_bar_fresh(int(_ts(9, 59)) + 15, now_ts=_ts(10, 0, 3), max_age_seconds=5.0) is False


def test_late_start() -> None:
    from prism.live.runner import validate_history_availability

    # Legitimate pre-open start (09:05 IST) allows empty current-day history.
    ok_pre, reason_pre = validate_history_availability([], session_date="2026-03-09", now_ts=_ts(9, 5, 0))
    assert ok_pre is True and reason_pre == "pre_open"

    # After open (10:00 IST), empty history or missing 09:15 open is unavailable.
    ok_empty, reason_empty = validate_history_availability([], session_date="2026-03-09", now_ts=_ts(10, 0, 2))
    assert ok_empty is False and reason_empty == "history_empty"

    missing_open = [{"ts": int(_ts(9, 16)), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}]
    ok_open, reason_open = validate_history_availability(missing_open, session_date="2026-03-09", now_ts=_ts(10, 0, 2))
    assert ok_open is False and reason_open == "missing_opening_bar"

    # Valid late start with 09:15..09:59 contiguous -> ready, prior history still optional unless required.
    bars = [
        {"ts": int(_ts(9, 15)) + i * 60, "open": 25000.0, "high": 25002.0, "low": 24998.0, "close": 25000.0, "volume": 1.0}
        for i in range(45)
    ]
    ok_late, reason_late = validate_history_availability(bars, session_date="2026-03-09", now_ts=_ts(10, 0, 2))
    assert ok_late is True and reason_late == "ok"

    ok_prior, reason_prior = validate_history_availability(
        bars, session_date="2026-03-09", now_ts=_ts(10, 0, 2), require_prior_session=True
    )
    assert ok_prior is False and reason_prior == "missing_prior_session"


def test_gap_persists() -> None:
    from prism.live.runner import FeedSilenceWatchdog

    builder = MinuteBarBuilder()
    builder.on_tick("NIFTY", 25000.0, _ts(9, 30, 5), receipt_ts=_ts(9, 30, 5))
    # Jump straight to 09:32 -> 09:31 is confirmed intraday gap!
    builder.on_tick("NIFTY", 25005.0, _ts(9, 32, 1), receipt_ts=_ts(9, 32, 1))
    assert ("NIFTY", int(_ts(9, 31))) in builder.missing_bars
    assert builder.has_gap_or_conflict("NIFTY") is True

    # Even after subsequent clean minutes, gap flag remains latched for the session.
    builder.on_tick("NIFTY", 25006.0, _ts(9, 33, 1), receipt_ts=_ts(9, 33, 1))
    assert builder.has_gap_or_conflict("NIFTY") is True

    # FeedSilenceWatchdog detects 3 minutes (180s) of silence independently of ticks.
    wd = FeedSilenceWatchdog(max_silence_seconds=180.0, started_ts=_ts(9, 30, 0))
    assert wd.is_silent(_ts(9, 32, 59)) is False
    assert wd.is_silent(_ts(9, 33, 0)) is True
    wd.record_tick(_ts(9, 33, 1))
    assert wd.is_silent(_ts(9, 34, 0)) is False


def test_review_fixes_multisession_backfill_and_nonfinite_ticks() -> None:
    builder = MinuteBarBuilder()
    # Non-finite prices and timestamps rejected.
    with pytest.raises(ValueError):
        builder.on_tick("NIFTY", float("nan"), _ts(9, 30, 0))
    with pytest.raises(ValueError):
        builder.on_tick("NIFTY", float("inf"), _ts(9, 30, 0))
    with pytest.raises(ValueError):
        builder.on_tick("NIFTY", 25000.0, float("nan"))

    # Two consecutive trading days (Fri 09:15..15:29, Mon 09:15..09:20) must NOT report overnight weekend minutes as missing!
    bars = []
    fri_start = int(_ts(9, 15, 0, day="2026-03-06"))
    for i in range(375):
        bars.append({"ts": fri_start + i * 60, "open": 25000.0, "high": 25002.0, "low": 24998.0, "close": 25000.0, "volume": 1.0})
    mon_start = int(_ts(9, 15, 0, day="2026-03-09"))
    for i in range(6):
        bars.append({"ts": mon_start + i * 60, "open": 25000.0, "high": 25002.0, "low": 24998.0, "close": 25000.0, "volume": 1.0})
    rep = builder.apply_backfill("NIFTY", bars, now_ts=_ts(9, 21, 1, day="2026-03-09"))
    assert rep["missing_bars"] == []
    assert builder.has_gap_or_conflict("NIFTY") is False
