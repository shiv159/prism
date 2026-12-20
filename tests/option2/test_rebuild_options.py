"""Tests for causal Black-76 option reconstruction (Task 3 / P0 Fix #2)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.data.rebuild_options import (
    black76_price,
    calibrate_sigma_eff,
    quarantine_spikes,
    rebuild_contract,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _spot_frame(minutes: int = 12, start_spot: float = 25000.0, moves: list[float] | None = None) -> pd.DataFrame:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    rows = []
    spot = start_spot
    for i in range(minutes):
        delta = moves[i] if moves and i < len(moves) else 0.0
        nxt = spot + delta
        rows.append(
            {
                "ts": base + i * 60,
                "open": spot,
                "high": max(spot, nxt) + 2.0,
                "low": min(spot, nxt) - 2.0,
                "close": nxt,
                "volume": 100.0,
            }
        )
        spot = nxt
    return pd.DataFrame(rows)


def _raw_row(ts: int, close: float, spot: float, *, strike: float = 25000.0, opt_type: str = "CE", rel: int = 0, iv: float = 15.0, high: float | None = None) -> dict:
    return {
        "ts": ts,
        "strike": strike,
        "opt_type": opt_type,
        "rel_strike": rel,
        "open": close,
        "high": high if high is not None else close + 1.0,
        "low": max(0.05, close - 1.0),
        "close": close,
        "volume": 50.0,
        "spot": spot,
        "iv": iv,
        "oi": 1000.0,
    }


def test_no_future_leakage_across_gap_lengths() -> None:
    expiry = date(2026, 3, 12)
    spot = _spot_frame(minutes=15, start_spot=25000.0, moves=[0, 5, -3, 10, -2, 8, 12, -5, 4, 6, -10, 3, 2, 1, 0])
    ts_list = spot["ts"].tolist()

    # Prefix ends at T = index 5 (first 6 minutes, with a gap at index 3, 4, 5).
    prefix_raw = pd.DataFrame(
        [
            _raw_row(ts_list[0], 180.0, spot.loc[0, "close"]),
            _raw_row(ts_list[1], 182.0, spot.loc[1, "close"]),
            _raw_row(ts_list[2], 181.0, spot.loc[2, "close"]),
        ]
    )
    prefix_out = rebuild_contract(prefix_raw, spot.iloc[:6].copy(), expiry, 25000.0, "CE")

    # Case A: 1-minute gap (resumes at index 6).
    full_1m = pd.concat(
        [prefix_raw, pd.DataFrame([_raw_row(ts_list[6], 195.0, spot.loc[6, "close"])])],
        ignore_index=True,
    )
    out_a = rebuild_contract(full_1m, spot, expiry, 25000.0, "CE")

    # Case B: 5-minute gap (resumes at index 10).
    full_5m = pd.concat(
        [prefix_raw, pd.DataFrame([_raw_row(ts_list[10], 170.0, spot.loc[10, "close"])])],
        ignore_index=True,
    )
    out_b = rebuild_contract(full_5m, spot, expiry, 25000.0, "CE")

    # Case C: total tail dropout (never resumes).
    out_c = rebuild_contract(prefix_raw, spot, expiry, 25000.0, "CE")

    cutoff = ts_list[5]
    for full_out in (out_a, out_b, out_c):
        sliced = full_out[full_out["ts"] <= cutoff].reset_index(drop=True)
        pd.testing.assert_frame_equal(prefix_out.reset_index(drop=True), sliced, check_exact=True)


def test_every_missing_minute_is_b76_synth_estimated_true() -> None:
    expiry = date(2026, 3, 12)
    spot = _spot_frame(minutes=8, start_spot=25000.0, moves=[0, 2, 3, 5, -4, 1, 2, 0])
    ts_list = spot["ts"].tolist()
    raw = pd.DataFrame(
        [
            _raw_row(ts_list[1], 180.0, spot.loc[1, "close"]),
            _raw_row(ts_list[6], 184.0, spot.loc[6, "close"]),
        ]
    )
    out = rebuild_contract(raw, spot, expiry, 25000.0, "CE")

    # No backward fill before first real print (index 0 omitted).
    assert ts_list[0] not in out["ts"].tolist()
    assert "CARRY_1_2M" not in set(out["fill_source"])

    real_rows = out[out["ts"].isin([ts_list[1], ts_list[6]])]
    assert set(real_rows["fill_source"]) == {"REAL"}
    assert (real_rows["estimated"] == False).all()  # noqa: E712

    synth_rows = out[~out["ts"].isin([ts_list[1], ts_list[6]])]
    assert len(synth_rows) == 5
    assert set(synth_rows["fill_source"]) == {"B76_SYNTH"}
    assert (synth_rows["estimated"] == True).all()  # noqa: E712


def test_c0_continuity_at_last_real_bar() -> None:
    t_years = 3.0 / 365.0
    sigma = calibrate_sigma_eff(185.0, 25000.0, 25000.0, t_years, "CE", iv_fallback=0.15)
    assert sigma is not None
    repriced = black76_price(25000.0, 25000.0, t_years, sigma, "CE")
    assert abs(repriced - 185.0) <= 0.05

    # Intrinsic floor when sigma <= 0.
    assert black76_price(25100.0, 25000.0, t_years, 0.0, "CE") == pytest.approx(100.0)
    assert black76_price(24900.0, 25000.0, t_years, 0.0, "CE") == pytest.approx(0.05)


def test_quarantines_single_minute_spike() -> None:
    spot = _spot_frame(minutes=4, start_spot=25000.0, moves=[0, 5.0, 2.0, 0.0])  # ~0.02% move
    ts_list = spot["ts"].tolist()
    raw = pd.DataFrame(
        [
            _raw_row(ts_list[0], 100.0, spot.loc[0, "close"]),
            _raw_row(ts_list[1], 100.0, spot.loc[1, "close"], high=400.0),  # 4x spike
            _raw_row(ts_list[2], 102.0, spot.loc[2, "close"]),
        ]
    )
    cleaned = quarantine_spikes(raw, spot)
    assert cleaned.loc[cleaned["ts"] == ts_list[1], "quarantined"].iloc[0] == True  # noqa: E712
    assert cleaned.loc[cleaned["ts"] == ts_list[0], "quarantined"].iloc[0] == False  # noqa: E712

    out = rebuild_contract(raw, spot, date(2026, 3, 12), 25000.0, "CE")
    row_spike = out[out["ts"] == ts_list[1]].iloc[0]
    assert row_spike["fill_source"] == "B76_SYNTH"
    assert row_spike["estimated"] == True  # noqa: E712


def test_preserves_last_sigma_when_real_bar_calibration_fails() -> None:
    expiry = date(2026, 3, 12)
    spot = _spot_frame(minutes=4, start_spot=25000.0, moves=[0, 0, 0, 0])
    ts_list = spot["ts"].tolist()
    raw = pd.DataFrame(
        [
            # Bar 0: valid ATM option at 185 -> calibrates real sigma > 0
            _raw_row(ts_list[0], 185.0, 25000.0, iv=0.0),
            # Bar 1: degenerate real print at 0.05 (below intrinsic/time value) with iv=0 -> calibration returns None
            _raw_row(ts_list[1], 0.05, 25000.0, iv=0.0),
            # Bar 2: missing -> must reuse sigma from bar 0 instead of collapsing to 0.05
        ]
    )
    out = rebuild_contract(raw, spot, expiry, 25000.0, "CE")
    row_synth = out[out["ts"] == ts_list[2]].iloc[0]
    assert row_synth["fill_source"] == "B76_SYNTH"
    assert row_synth["close"] > 50.0


def test_normalizes_percentage_iv_unconditionally() -> None:
    # Real Dhan v2 data reports IV in percent (e.g. 1.2 means 1.2% = 0.012, NOT 120%).
    expiry = date(2026, 3, 12)
    spot = _spot_frame(minutes=3, start_spot=25000.0, moves=[0, 0, 0])
    ts_list = spot["ts"].tolist()
    # Deep ITM CE where intrinsic=200 and last_price=200.0 -> calibration returns None, falling back to iv=1.2%
    raw = pd.DataFrame(
        [
            _raw_row(ts_list[0], 200.0, 25200.0, strike=25000.0, iv=1.2),
            # Bar 1 missing -> must use sigma=0.012 (tiny time value), NOT sigma=1.2 (huge time value!)
        ]
    )
    spot["open"] = 25200.0
    spot["high"] = 25202.0
    spot["low"] = 25198.0
    spot["close"] = 25200.0
    out = rebuild_contract(raw, spot, expiry, 25000.0, "CE")
    row_synth = out[out["ts"] == ts_list[1]].iloc[0]
    assert row_synth["fill_source"] == "B76_SYNTH"
    # With sigma=0.012, 3-day deep-ITM CE ~ 200. With buggy sigma=1.2, price would be > 1000!
    assert row_synth["close"] < 210.0


def test_handles_pd_na_iv_gracefully() -> None:
    expiry = date(2026, 3, 12)
    spot = _spot_frame(minutes=3, start_spot=25000.0, moves=[0, 0, 0])
    ts_list = spot["ts"].tolist()
    raw = pd.DataFrame([_raw_row(ts_list[0], 185.0, 25000.0, iv=float("nan"))])
    raw["iv"] = pd.array([pd.NA], dtype="Float64")
    out = rebuild_contract(raw, spot, expiry, 25000.0, "CE")
    assert len(out) == 3
    assert out.iloc[1]["fill_source"] == "B76_SYNTH"
