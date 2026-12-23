"""Tests for dated expiry mapping, monthly replacement, 2025 weekday change, lots, and option view."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.data.expiry_map import (
    build_option_view,
    check_held_strike_coverage,
    cross_check_contracts,
    session_contracts,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _ts(day: str, hour: int, minute: int) -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour, minute, tzinfo=IST).timestamp())


def test_expiry_map_march_2026_monthly_replacement_and_holidays() -> None:
    contracts = session_contracts("2026-03-24", "2026-03-31")
    # 2026-03-26 (holiday) and 2026-03-28/29 (weekend) and 2026-03-31 (holiday) are excluded.
    assert "2026-03-26" not in contracts
    assert "2026-03-28" not in contracts
    assert "2026-03-31" not in contracts
    assert contracts["2026-03-24"].expiry == date(2026, 3, 24)
    assert contracts["2026-03-24"].expiry_flag == "WEEK"
    # Monthly replacement week: Mar 25, 27, 30 map to 2026-03-30 (MONTH), shifted from Mar 31.
    for day in ("2026-03-25", "2026-03-27", "2026-03-30"):
        assert contracts[day].expiry == date(2026, 3, 30)
        assert contracts[day].expiry_flag == "MONTH"
        assert contracts[day].is_monthly is True
        assert contracts[day].lot_size == 65
        # Calendar expectations alone cannot mark vendor series verified.
        assert contracts[day].verified is False

    # Looking beyond requested end_date finds the next expiry.
    single = session_contracts("2026-03-25", "2026-03-25")
    assert single["2026-03-25"].expiry == date(2026, 3, 30)
    after_mar = session_contracts("2026-04-01", "2026-04-01")
    assert after_mar["2026-04-01"].expiry == date(2026, 4, 7)
    assert after_mar["2026-04-01"].expiry_flag == "WEEK"


def test_expiry_map_2025_weekday_change_and_historical_lots() -> None:
    contracts = session_contracts("2025-08-25", "2025-09-05")
    # Before Sept 2025: NIFTY expiry on Thursday.
    assert contracts["2025-08-25"].expiry == date(2025, 8, 28)
    assert contracts["2025-08-25"].expiry.strftime("%a") == "Thu"
    # From Sept 2025: NIFTY expiry moved to Tuesday.
    assert contracts["2025-08-29"].expiry == date(2025, 9, 2)
    assert contracts["2025-09-02"].expiry == date(2025, 9, 2)
    assert contracts["2025-09-02"].expiry.strftime("%a") == "Tue"
    assert contracts["2025-09-02"].lot_size == 75

    # Historical lot size transitions.
    assert session_contracts("2024-04-01", "2024-04-01")["2024-04-01"].lot_size == 50
    assert session_contracts("2024-06-03", "2024-06-03")["2024-06-03"].lot_size == 25
    assert session_contracts("2025-01-02", "2025-01-02")["2025-01-02"].lot_size == 75
    assert session_contracts("2026-03-30", "2026-03-30")["2026-03-30"].lot_size == 65


def test_expiry_map_cross_check_requires_independent_dated_evidence() -> None:
    contracts = session_contracts("2026-03-25", "2026-03-30")
    records = pd.DataFrame(
        [
            {"session_ist": "2026-03-25", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:abc"},
            {"session_ist": "2026-03-27", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:def"},
            {"session_ist": "2026-03-30", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:ghi"},
        ]
    )
    checked = cross_check_contracts(contracts, records)
    assert all(checked[d].verified for d in ("2026-03-25", "2026-03-27", "2026-03-30"))

    # Disagreement with calendar expectation must fail closed.
    bad = records.copy()
    bad.loc[2, "verified_expiry"] = "2026-04-07"
    with pytest.raises(ValueError, match="mismatch"):
        cross_check_contracts(contracts, bad)


def test_expiry_map_build_option_view_dedup_conflicts_spikes_and_band_coverage() -> None:
    contracts = session_contracts("2026-03-30", "2026-03-30")
    t0, t1, t2 = _ts("2026-03-30", 9, 15), _ts("2026-03-30", 9, 16), _ts("2026-03-30", 9, 17)
    spot = pd.DataFrame(
        [
            {"ts": t0, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 100.0},
            {"ts": t1, "open": 25000.0, "high": 25004.0, "low": 24996.0, "close": 25001.0, "volume": 100.0},
            {"ts": t2, "open": 25001.0, "high": 25005.0, "low": 24997.0, "close": 25002.0, "volume": 100.0},
        ]
    )
    raw = pd.DataFrame(
        [
            # Identical duplicate at t0 (e.g. overlapping rel_strike 0 and -1) -> deduped cleanly.
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 0, "opt_type": "CALL", "ts": t0, "strike": 25000.0, "spot": 25000.0, "open": 100.0, "high": 102.0, "low": 98.0, "close": 101.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": -1, "opt_type": "CE", "ts": t0, "strike": 25000.0, "spot": 25000.0, "open": 100.0, "high": 102.0, "low": 98.0, "close": 101.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
            # Conflicting OHLC at t1 -> quarantined (NOT silently picked).
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 0, "opt_type": "CE", "ts": t1, "strike": 25000.0, "spot": 25001.0, "open": 101.0, "high": 103.0, "low": 99.0, "close": 102.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 1, "opt_type": "CE", "ts": t1, "strike": 25000.0, "spot": 25001.0, "open": 111.0, "high": 113.0, "low": 109.0, "close": 112.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
            # Single-minute spike at t2 (high > 3 * max(o,c) while Spot moved < 0.2%) -> quarantined.
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 0, "opt_type": "CE", "ts": t2, "strike": 25000.0, "spot": 25002.0, "open": 100.0, "high": 450.0, "low": 99.0, "close": 101.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
        ]
    )
    view, audit = build_option_view(raw, spot, contracts)
    assert len(view) == 1
    assert int(view.iloc[0]["ts"]) == t0
    assert view.iloc[0]["expiry"] == "2026-03-30"
    assert view.iloc[0]["opt_type"] == "CE"
    assert audit["duplicates_removed"] == 1
    assert audit["conflicts_quarantined"] == 2
    assert audit["spikes_quarantined"] == 1
    assert len(audit["quarantined_rows"]) == 3
    assert audit["verified"] is False  # unverified contracts_by_day cannot yield verified=True

    # Missing held strike (e.g. option leaves downloaded band while held) -> visible coverage failure, no substitute.
    cov = check_held_strike_coverage(
        view,
        underlying="NIFTY",
        expiry="2026-03-30",
        strike=25000.0,
        opt_type="CE",
        expected_ts=[t0, t1, t2],
    )
    assert cov["covered_bars"] == 1
    assert cov["missing_bars"] == 2
    assert cov["missing_ts"] == [t1, t2]
    assert cov["complete"] is False
    assert cov["substituted"] is False


def test_review_fixes_missing_session_and_duplicate_index_in_option_view() -> None:
    contracts = session_contracts("2026-03-25", "2026-03-30")
    records = pd.DataFrame(
        [
            {"session_ist": "2026-03-25", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:a"},
            {"session_ist": "2026-03-27", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:b"},
            {"session_ist": "2026-03-30", "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "verified_expiry": "2026-03-30", "verification_status": "VERIFIED", "evidence_source": "nse_bhavcopy", "evidence_ref": "sha256:c"},
        ]
    )
    checked = cross_check_contracts(contracts, records)
    t0 = _ts("2026-03-30", 9, 15)
    spot = pd.DataFrame([{"ts": t0, "open": 25000.0, "high": 25002.0, "low": 24998.0, "close": 25000.0, "volume": 100.0}])
    # Provide rows ONLY for 2026-03-30 (missing 03-25 and 03-27 completely!) with duplicate index label 0.
    raw = pd.DataFrame(
        [
            {"underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 0, "opt_type": "CE", "ts": t0, "strike": 25000.0, "spot": 25000.0, "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
            {"underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "opt_type": "CE", "ts": t0, "strike": 25000.0, "spot": 25000.0, "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "iv": 15.0, "oi": 1000.0},
        ],
        index=[0, 0],
    )
    view, audit = build_option_view(raw, spot, checked)
    assert len(view) == 1
    assert audit["verified"] is False
    assert "2026-03-25" in audit["missing_sessions"]
    assert "2026-03-27" in audit["missing_sessions"]


@pytest.mark.parametrize("changes", [{"volume": 0}, {"underlying": "OTHER"}, {"expiry": "2026-04-07"}])
def test_discarded_rows_cannot_verify_session(changes):
    from dataclasses import replace

    day = "2026-03-30"
    contract = replace(session_contracts(day, day)[day], verified=True)
    ts = _ts(day, 9, 15)
    row = dict(underlying="NIFTY", expiry_flag="MONTH", expiry_code=1, rel_strike=0,
               opt_type="CE", ts=ts, strike=25000, open=100, high=101, low=99, close=100, volume=65)
    row.update(changes)
    view, audit = build_option_view(pd.DataFrame([row]), pd.DataFrame([dict(ts=ts, open=25000, close=25000)]), {day: contract})
    assert view.empty
    assert audit["missing_sessions"] == [day]
    assert not audit["verified"]


def test_weekly_series_requires_dated_match_and_deduplicates_monthly():
    day = "2026-03-27"
    contracts = session_contracts(day, day)
    evidence = dict(session_ist=day, underlying="NIFTY", expiry_flag="WEEK", expiry_code=1,
                    verified_expiry="2026-03-30", verification_status="VERIFIED",
                    evidence_source="nse_bhavcopy", evidence_ref="weekly")
    row = dict(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, rel_strike=0,
               opt_type="CE", ts=_ts(day, 9, 20), strike=25000, open=100, high=102,
               low=99, close=100, volume=65)

    def view(records, rows):
        checked = cross_check_contracts(contracts, pd.DataFrame(records))
        return build_option_view(pd.DataFrame(rows), pd.DataFrame(), checked)

    wrong = dict(evidence, verified_expiry="2026-04-07")
    data, audit = view([wrong], [row])
    assert data.empty and not audit["verified"]
    data, audit = view([evidence], [row])
    assert audit["verified"] and data.iloc[0]["expiry"] == "2026-03-30"
    assert data.iloc[0]["evidence_ref"] == "weekly"

    both = [evidence, dict(evidence, expiry_flag="MONTH", evidence_ref="monthly")]
    monthly = dict(row, expiry_flag="MONTH")
    data, audit = view(both, [row, monthly])
    assert len(data) == 1 and audit["duplicates_removed"] == 1 and audit["verified"]
    data, audit = view(both, [row, dict(monthly, close=101)])
    assert data.empty and audit["conflicts_quarantined"] == 2 and not audit["verified"]
