"""Tests for offline Phase 1 contract planner (five deliverables, TDD)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.core.decisions import SpotSignal
from prism.data.contract_planner import (
    ExpiryVerification,
    UnverifiedExpiryError,
    attach_verified_expiries,
    build_coverage_report,
    build_signal_manifest,
    compare_download_estimates,
    dhan_offset_for_strike,
    format_option_symbol,
    generate_candidate_signals,
    load_expiry_registry,
    reconstruct_verified_contracts,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _ts(day: str, hh: int, mm: int) -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hh, mm, tzinfo=IST).timestamp())


def _signal_after_price_rise(session: pd.DataFrame) -> list[SpotSignal]:
    row = session.loc[session["close"] > 25000].iloc[0]
    return [SpotSignal(int(row.ts), 1, "CE", 25000, float(row.close), 24990, 25080, "test")]


def _spot_session(day: str = "2026-03-09") -> pd.DataFrame:
    """Synthetic 30-bar session starting 09:15 IST with a clear CE breakout and upward drift."""
    rows = []
    # 09:15..09:29 (15 bars): range high=25010, low=24990, closes=25000.
    for i in range(15):
        rows.append(
            {
                "ts": _ts(day, 9, 15 + i),
                "open": 25000.0,
                "high": 25010.0,
                "low": 24990.0,
                "close": 25000.0,
                "volume": 100.0,
            }
        )
    # 09:30: breakout bar close=25020 -> CE signal (strike 25000, stop=24990, target=25080).
    # 09:31: entry bar close=25055 -> ATM=25050, dhan_rel_strike=-1.
    # 09:32: hold bar close=25100 -> hits target 25080! exit_signal_ts=09:32, ATM=25100, rel=-2.
    # 09:33: exit fill bar close=25110 -> ATM=25100, rel=-2.
    # 09:34..09:44: stays high so no extra re-entry.
    closes = [25020.0, 25055.0, 25100.0, 25110.0, 25115.0, 25120.0]
    for i, close in enumerate(closes):
        rows.append(
            {
                "ts": _ts(day, 9, 30 + i),
                "open": close - 2.0,
                "high": close + 3.0,
                "low": close - 4.0,
                "close": close,
                "volume": 120.0,
            }
        )
    return pd.DataFrame(rows)


def _rolling_row(
    ts: int,
    strike: float,
    spot: float,
    *,
    close: float = 120.0,
    opt_type: str = "CE",
    rel_strike: int = 0,
    underlying: str = "NIFTY",
    expiry_flag: str = "WEEK",
    expiry_code: int = 1,
    high: float | None = None,
    low: float | None = None,
    iv: float = 14.0,
) -> dict:
    return {
        "underlying": underlying,
        "expiry_flag": expiry_flag,
        "expiry_code": expiry_code,
        "rel_strike": rel_strike,
        "opt_type": opt_type,
        "ts": ts,
        "open": close,
        "high": high if high is not None else close + 2.0,
        "low": low if low is not None else max(0.05, close - 2.0),
        "close": close,
        "volume": 50.0,
        "strike": strike,
        "spot": spot,
        "iv": iv,
        "oi": 1000.0,
    }


def _verified_registry(day: str = "2026-03-09", expiry: str = "2026-03-10") -> dict:
    return load_expiry_registry(
        [
            ExpiryVerification(
                session_ist=day,
                underlying="NIFTY",
                expiry_flag="WEEK",
                expiry_code=1,
                verified_expiry=expiry,
                verification_status="VERIFIED",
                evidence_source="nse_fo_bhavcopy_plus_intraday",
                evidence_ref="FAOP-2026-03-10-check",
            )
        ]
    )


def test_dhan_offset_sign_and_symbol_format() -> None:
    # Selected 24100 PE when ATM is 24250 => signed Dhan offset is -3 (ATM-3).
    assert dhan_offset_for_strike(24100, 24250.0, 50, "PE") == -3
    assert dhan_offset_for_strike(25100, 25000.0, 50, "CE") == 2
    assert format_option_symbol("NIFTY", date(2026, 3, 10), 24100, "PE") == "NIFTY10MAR2624100PE"
    with pytest.raises(ValueError, match="multiple of step"):
        dhan_offset_for_strike(24125, 24250.0, 50, "PE")


def test_signal_manifest_tracks_fixed_strike_with_plus_minus_one_padding() -> None:
    spot = _spot_session("2026-03-09")
    candidates = generate_candidate_signals(
        spot,
        strategies={"test": _signal_after_price_rise},
        offset_pad=1,
        max_offset=10,
        expiry_registry=_verified_registry("2026-03-09", "2026-03-10"),
    )
    assert len(candidates) == 1
    sig = candidates.iloc[0]
    assert sig["session_ist"] == "2026-03-09"
    assert sig["strike"] == 25000
    assert sig["side"] == "CE"
    assert sig["decision_ts"] == _ts("2026-03-09", 9, 30)
    assert sig["entry_ts"] == _ts("2026-03-09", 9, 31)
    assert sig["exit_signal_ts"] == _ts("2026-03-09", 9, 32)
    assert sig["exit_fill_ts"] == _ts("2026-03-09", 9, 33)
    assert sig["exit_reason"] == "target"
    # Across 09:31 (ATM 25050 -> -1), 09:32 (ATM 25100 -> -2), 09:33 (ATM 25100 -> -2).
    assert sig["min_dhan_rel_strike"] == -2
    assert sig["max_dhan_rel_strike"] == -1
    assert sig["padded_min_rel"] == -3
    assert sig["padded_max_rel"] == 0
    assert not bool(sig["clamped_out_of_range"])
    assert sig["expiry"] == "2026-03-10"
    assert sig["expiry_verification_status"] == "VERIFIED"

    manifest = build_signal_manifest(candidates, offset_pad=1, max_offset=10)
    offsets = manifest["offset"].tolist()
    assert offsets == [-3, -2, -1, 0]
    roles = dict(zip(manifest["offset"], manifest["slot_role"]))
    assert roles == {-3: "padding", -2: "core", -1: "core", 0: "padding"}
    assert set(manifest["strike"]) == {"ATM-3", "ATM-2", "ATM-1", "ATM"}
    assert set(manifest["option_type"]) == {"CALL"}
    # Verified expiry still holds pending window verification (no executable payload).
    assert set(manifest["status"]) == {"HOLD_VERIFY_WINDOW"}


def test_signal_manifest_flags_out_of_range_clamping_beyond_atm_10() -> None:
    spot = _spot_session("2026-03-09")
    # Push 09:31 close far above entry strike so required offset drops below ATM-10.
    spot.loc[spot["ts"] == _ts("2026-03-09", 9, 31), ["open", "high", "low", "close"]] = [
        25600.0, 25610.0, 25595.0, 25600.0
    ]
    candidates = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, offset_pad=1, max_offset=10)
    sig = candidates.iloc[0]
    assert sig["min_dhan_rel_strike"] < -10
    assert sig["padded_min_rel"] == -10
    assert bool(sig["clamped_out_of_range"]) is True


def test_expiry_registry_rejects_missing_evidence_and_conflicts() -> None:
    with pytest.raises(UnverifiedExpiryError, match="evidence"):
        load_expiry_registry(
            [
                ExpiryVerification(
                    session_ist="2026-03-09",
                    underlying="NIFTY",
                    expiry_flag="WEEK",
                    expiry_code=1,
                    verified_expiry="2026-03-10",
                    verification_status="VERIFIED",
                    evidence_source="candidate",
                    evidence_ref="ref-1",
                )
            ]
        )

    with pytest.raises(UnverifiedExpiryError, match="before session"):
        load_expiry_registry(
            [
                ExpiryVerification(
                    session_ist="2026-03-11",
                    underlying="NIFTY",
                    expiry_flag="WEEK",
                    expiry_code=1,
                    verified_expiry="2026-03-10",
                    verification_status="VERIFIED",
                    evidence_source="nse_fo_bhavcopy",
                    evidence_ref="bhav-2026-03-11",
                )
            ]
        )

    with pytest.raises(UnverifiedExpiryError, match="conflicting"):
        load_expiry_registry(
            [
                ExpiryVerification(
                    session_ist="2026-03-09",
                    underlying="NIFTY",
                    expiry_flag="WEEK",
                    expiry_code=1,
                    verified_expiry="2026-03-10",
                    verification_status="VERIFIED",
                    evidence_source="nse_fo_bhavcopy",
                    evidence_ref="ref-1",
                ),
                ExpiryVerification(
                    session_ist="2026-03-09",
                    underlying="NIFTY",
                    expiry_flag="WEEK",
                    expiry_code=1,
                    verified_expiry="2026-03-17",
                    verification_status="VERIFIED",
                    evidence_source="nse_fo_bhavcopy",
                    evidence_ref="ref-2",
                ),
            ]
        )


def test_attach_verified_expiries_blocks_unverified_and_mismatched_rows() -> None:
    raw = pd.DataFrame([_rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, rel_strike=-1)])

    with pytest.raises(UnverifiedExpiryError):
        attach_verified_expiries(raw, {}, strict=True)

    non_strict = attach_verified_expiries(raw, {}, strict=False)
    assert non_strict.iloc[0]["expiry"] is None
    assert non_strict.iloc[0]["expiry_verification_status"] == "UNVERIFIED"

    # Existing contradictory expiry column must fail even when registry is VERIFIED.
    raw_bad = raw.copy()
    raw_bad["expiry"] = "2026-03-17"
    with pytest.raises(UnverifiedExpiryError, match="disagrees"):
        attach_verified_expiries(raw_bad, _verified_registry("2026-03-09", "2026-03-10"), strict=True)


def test_coverage_report_separates_entry_intermediate_and_exit_gaps() -> None:
    spot = _spot_session("2026-03-09")
    registry = _verified_registry("2026-03-09", "2026-03-10")
    candidates = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, expiry_registry=registry)

    # Provide entry (09:31) and exit_fill (09:33), omit intermediate (09:32).
    raw = pd.DataFrame(
        [
            _rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=120.0, rel_strike=-1),
            _rolling_row(_ts("2026-03-09", 9, 33), 25000.0, 25110.0, close=160.0, rel_strike=-2),
        ]
    )
    report, summary = build_coverage_report(candidates, raw, spot, expiry_registry=registry)
    row = report.iloc[0]
    assert bool(row["entry_available"]) is True
    assert bool(row["exit_signal_available"]) is False
    assert bool(row["exit_fill_available"]) is True
    assert row["intermediate_expected"] == 1  # 09:32 strictly between 09:31 entry and 09:33 exit_fill
    assert row["intermediate_available"] == 0
    assert row["intermediate_missing"] == 1
    assert bool(row["continuous_available"]) is False
    assert bool(row["ready_for_backtest"]) is False
    assert "09:32" in row["missing_intermediate_sample"]
    assert summary["continuous_available"] == 0
    assert summary["ready_for_backtest"] == 0
    band_map = {item["offset"]: item["candidates_covered"] for item in summary["strike_band_coverage"]}
    assert band_map[1] == 0
    assert band_map[2] == 1

    # Unverified registry => even full continuous candles are NOT ready_for_backtest.
    raw_full = pd.concat(
        [raw, pd.DataFrame([_rolling_row(_ts("2026-03-09", 9, 32), 25000.0, 25100.0, close=145.0, rel_strike=-2)])],
        ignore_index=True,
    )
    unver_cands = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise})
    rep_unver, sum_unver = build_coverage_report(unver_cands, raw_full, spot, expiry_registry=None)
    assert bool(rep_unver.iloc[0]["continuous_available"]) is True
    assert bool(rep_unver.iloc[0]["expiry_verified"]) is False
    assert bool(rep_unver.iloc[0]["ready_for_backtest"]) is False
    assert sum_unver["ready_for_backtest"] == 0


def test_reconstruct_verified_contracts_reuses_rebuild_and_excludes_synthetic() -> None:
    spot = _spot_session("2026-03-09")
    registry = _verified_registry("2026-03-09", "2026-03-10")

    # Provide 09:31 and 09:33 (09:32 missing -> B76_SYNTH excluded), plus a spike at 09:34 (quarantined).
    raw = pd.DataFrame(
        [
            _rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=120.0, rel_strike=-1),
            _rolling_row(_ts("2026-03-09", 9, 33), 25000.0, 25110.0, close=160.0, rel_strike=-2),
            _rolling_row(_ts("2026-03-09", 9, 34), 25000.0, 25115.0, close=162.0, high=600.0, rel_strike=-2),
        ]
    )

    with pytest.raises(UnverifiedExpiryError):
        reconstruct_verified_contracts(raw, spot, {})

    res = reconstruct_verified_contracts(raw, spot, registry)
    sym = "NIFTY09MAR26"  # sanity check below uses actual expiry date 10MAR26
    assert sym not in res.by_symbol
    assert "NIFTY10MAR2625000CE" in res.by_symbol
    frame = res.by_symbol["NIFTY10MAR2625000CE"]
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert str(frame.index.tz) == "Asia/Kolkata"
    assert len(frame) == 2
    assert set(frame["fill_source"]) == {"REAL"}
    assert (frame["estimated"] == False).all()  # noqa: E712
    assert res.audit["synthetic_rows_excluded"] >= 1
    assert res.audit["quarantined_spike_rows"] == 1
    assert res.audit["output_real_rows"] == 2
    assert len(res.combined) == 2
    assert set(res.combined["expiry"]) == {"2026-03-10"}

    # Conflicting duplicate OHLC for same dated contract timestamp must raise.
    raw_conflict = pd.concat(
        [raw, pd.DataFrame([_rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=125.0, rel_strike=0)])],
        ignore_index=True,
    )
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        reconstruct_verified_contracts(raw_conflict, spot, registry)


def test_download_estimate_compares_signal_driven_against_fixed_bands() -> None:
    spot = _spot_session("2026-03-09")
    candidates = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, offset_pad=1, max_offset=10)
    manifest = build_signal_manifest(candidates, offset_pad=1, max_offset=10)

    # Simulate 2 cached slots inside ATM±4 on March 9.
    cached_by_band = {
        "signal_driven_exact": 1,
        "signal_driven_padded": 2,
        "fixed_atm_4": 2,
        "fixed_atm_5": 2,
        "fixed_atm_10": 2,
    }
    est = compare_download_estimates(
        manifest,
        session_count=19,
        spot_cached_sessions=3,
        spot_measured_sessions=1,
        cached_option_slots_by_band=cached_by_band,
    )
    by_mode = est.set_index("mode")
    assert by_mode.loc["signal_driven_exact", "measured_series_days"] == 2
    assert by_mode.loc["signal_driven_padded", "measured_series_days"] == 4
    assert by_mode.loc["signal_driven_padded", "estimate_basis"] == "PROJECTED_FROM_1_SESSIONS"
    assert by_mode.loc["fixed_atm_4", "total_series_days_gross"] == 19 * 18
    assert by_mode.loc["fixed_atm_5", "total_series_days_gross"] == 19 * 22
    assert by_mode.loc["fixed_atm_10", "total_series_days_gross"] == 19 * 42
    assert by_mode.loc["fixed_atm_4", "missing_requests_1day"] == 19 * 18 - 2
    assert by_mode.loc["fixed_atm_10", "spot_missing_requests_1day"] == 16
    assert by_mode.loc["fixed_atm_10", "clock_status"] == "UNRESOLVED_SOURCE"
    assert by_mode.loc["fixed_atm_4", "max_option_rows"] == 19 * 18 * 375
    assert by_mode.loc["fixed_atm_4", "pct_vs_atm10"] == pytest.approx(round(18 / 42 * 100.0, 1))


def test_generate_candidate_signals_respects_entry_until_cutoff() -> None:
    day = "2026-03-10"
    rows = []
    # 09:15..14:58 flat at 25000, then breakout at 14:59 (entry 15:00 == entry_until -> excluded).
    # Create a 30-min session shifted right up to 15:05 IST.
    start_min = 14 * 60 + 40
    for i in range(26):
        total = start_min + i
        hh, mm = divmod(total, 60)
        close = 25000.0 if i < 19 else 25025.0  # breakout at 14:59 (index 19), entry at 15:00
        rows.append(
            {
                "ts": _ts(day, hh, mm),
                "open": close,
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
                "volume": 100.0,
            }
        )
    spot = pd.DataFrame(rows)
    with_cutoff = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, entry_until="15:00")
    without_cutoff = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, entry_until=None)
    assert len(with_cutoff) == 0
    assert len(without_cutoff) >= 1
    assert without_cutoff.iloc[0]["entry_ist"] == "15:00"


def test_coverage_flags_missing_minute_absent_from_both_spot_and_options() -> None:
    spot = _spot_session("2026-03-09")
    # Remove 09:32 from Spot AND omit 09:32 from rolling options!
    spot_gap = spot.loc[spot["ts"] != _ts("2026-03-09", 9, 32)].reset_index(drop=True)
    registry = _verified_registry("2026-03-09", "2026-03-10")
    candidates = generate_candidate_signals(spot_gap, strategies={"test": _signal_after_price_rise}, expiry_registry=registry)
    assert len(candidates) == 1
    sig = candidates.iloc[0]
    assert sig["entry_ts"] == _ts("2026-03-09", 9, 31)
    assert sig["exit_fill_ts"] == _ts("2026-03-09", 9, 34)  # target hits at 09:33 (09:32 missing) -> fill 09:34

    # Provide options at 09:31, 09:33, 09:34 — 09:32 is missing from BOTH Spot and options!
    raw = pd.DataFrame(
        [
            _rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=120.0, rel_strike=-1),
            _rolling_row(_ts("2026-03-09", 9, 33), 25000.0, 25110.0, close=160.0, rel_strike=-2),
            _rolling_row(_ts("2026-03-09", 9, 34), 25000.0, 25115.0, close=165.0, rel_strike=-2),
        ]
    )
    report, summary = build_coverage_report(candidates, raw, spot_gap, expiry_registry=registry)
    row = report.iloc[0]
    assert row["required_bars"] == 4  # independent 1m grid: 09:31, 09:32, 09:33, 09:34
    assert row["intermediate_missing"] == 1
    assert row["spot_missing_bars"] == 1
    assert "09:32" in row["missing_intermediate_sample"]
    assert bool(row["continuous_available"]) is False
    assert bool(row["ready_for_backtest"]) is False
    assert summary["ready_for_backtest"] == 0


def test_coverage_rejects_conflicting_expiry_on_raw_rolling_rows() -> None:
    spot = _spot_session("2026-03-09")
    registry = _verified_registry("2026-03-09", "2026-03-10")
    candidates = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise}, expiry_registry=registry)
    raw_bad = pd.DataFrame(
        [
            _rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=120.0, rel_strike=-1),
            _rolling_row(_ts("2026-03-09", 9, 32), 25000.0, 25100.0, close=145.0, rel_strike=-2),
            _rolling_row(_ts("2026-03-09", 9, 33), 25000.0, 25110.0, close=160.0, rel_strike=-2),
        ]
    )
    raw_bad["expiry"] = "2026-03-17"  # conflicts with verified 2026-03-10!
    with pytest.raises(UnverifiedExpiryError, match="disagrees"):
        build_coverage_report(candidates, raw_bad, spot, expiry_registry=registry)


def test_scheduled_exit_uses_candle_close_matching_openalgo() -> None:
    day = "2026-03-09"
    # Build 09:15..15:09 flat-ish session that breaks out at 14:40 and never hits stop/target.
    rows = []
    start_min = 9 * 60 + 15
    end_min = 15 * 60 + 9
    for total in range(start_min, end_min + 1):
        hh, mm = divmod(total, 60)
        if total < 9 * 60 + 30:
            close, high, low = 25000.0, 25050.0, 24950.0
        elif total < 14 * 60 + 40:
            close, high, low = 25000.0, 25020.0, 24980.0
        else:
            close, high, low = 25060.0, 25070.0, 25040.0  # breakout at 14:40, stop=24950, target=25280
        rows.append(
            {
                "ts": _ts(day, hh, mm),
                "open": close,
                "high": high,
                "low": low,
                "close": close,
                "volume": 100.0,
            }
        )
    spot = pd.DataFrame(rows)
    candidates = generate_candidate_signals(spot, strategies={"test": _signal_after_price_rise})
    assert len(candidates) == 1
    sig = candidates.iloc[0]
    assert sig["exit_reason"] == "scheduled"
    # Last evaluated candle opens 15:04 (closes 15:05 >= 15:05); expected fill is 15:05 open.
    assert sig["exit_signal_ist"] == "15:04"
    assert sig["exit_fill_ist"] == "15:05"


def test_truncated_session_never_falls_back_to_signal_candle_for_exit_fill() -> None:
    spot = _spot_session("2026-03-09")
    # Truncate immediately after target bar 09:32 (no 09:33 bar!).
    spot_trunc = spot.loc[spot["ts"] <= _ts("2026-03-09", 9, 32)].reset_index(drop=True)
    registry = _verified_registry("2026-03-09", "2026-03-10")
    candidates = generate_candidate_signals(spot_trunc, strategies={"test": _signal_after_price_rise}, expiry_registry=registry)
    assert len(candidates) == 1
    sig = candidates.iloc[0]
    assert sig["exit_signal_ts"] == _ts("2026-03-09", 9, 32)
    assert sig["exit_fill_ts"] == _ts("2026-03-09", 9, 33)  # must NOT collapse to 09:32

    raw = pd.DataFrame(
        [
            _rolling_row(_ts("2026-03-09", 9, 31), 25000.0, 25055.0, close=120.0, rel_strike=-1),
            _rolling_row(_ts("2026-03-09", 9, 32), 25000.0, 25100.0, close=145.0, rel_strike=-2),
        ]
    )
    report, summary = build_coverage_report(candidates, raw, spot_trunc, expiry_registry=registry)
    row = report.iloc[0]
    assert bool(row["exit_fill_available"]) is False
    assert bool(row["continuous_available"]) is False
    assert bool(row["ready_for_backtest"]) is False
    assert row["missing_exit_fill_ts"] == "09:33"
    assert summary["ready_for_backtest"] == 0
