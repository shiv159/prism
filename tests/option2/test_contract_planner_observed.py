"""Tests for observed-only filtering fast path in contract_planner."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.core.decisions import SpotSignal
from prism.core.execution import load_execution_config
from prism.data import contract_planner as cp
from prism.data.rebuild_options import rebuild_contract

IST = timezone(timedelta(hours=5, minutes=30))


def _spot_and_raw() -> tuple[pd.DataFrame, pd.DataFrame]:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    spot = pd.DataFrame(
        [
            {"ts": base + i * 60, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 100.0}
            for i in range(10)
        ]
    )
    # Only bars 0, 1, 5, 8 observed; bar 5 is a spike (high > 3 * max(open, close) with flat spot)!
    raw = pd.DataFrame(
        [
            {"ts": base + 0 * 60, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "spot": 25000.0, "iv": 15.0, "oi": 1000.0},
            {"ts": base + 1 * 60, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 101.0, "high": 103.0, "low": 99.0, "close": 101.0, "volume": 60.0, "spot": 25000.0, "iv": 15.0, "oi": 1050.0},
            {"ts": base + 5 * 60, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 100.0, "high": 450.0, "low": 99.0, "close": 102.0, "volume": 40.0, "spot": 25000.0, "iv": 15.0, "oi": 1100.0},
            {"ts": base + 8 * 60, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 98.0, "high": 100.0, "low": 96.0, "close": 99.0, "volume": 70.0, "spot": 25000.0, "iv": 15.0, "oi": 1200.0},
        ]
    )
    return spot, raw


def test_filter_observed_options_matches_rebuild_real_rows_without_synthesis(monkeypatch) -> None:
    spot, raw = _spot_and_raw()
    reg = cp.load_expiry_registry(
        [
            cp.ExpiryVerification(
                session_ist="2026-03-09",
                underlying="NIFTY",
                expiry_flag="WEEK",
                expiry_code=1,
                verified_expiry="2026-03-10",
                verification_status="VERIFIED",
                evidence_source="nse_bhavcopy",
                evidence_ref="ref-2026-03-09",
            )
        ]
    )
    rebuilt = rebuild_contract(raw, spot, date(2026, 3, 10), 25000.0, "CE", underlying="NIFTY")
    want = rebuilt.loc[rebuilt["fill_source"].eq("REAL") & ~rebuilt["estimated"]].reset_index(drop=True)

    # Ensure no synthetic Black-76 pricing is invoked at all!
    import prism.data.rebuild_options as ro

    monkeypatch.setattr(ro, "black76_price", lambda *a, **k: (_ for _ in ()).throw(AssertionError("synth called")))

    got, quarantined = cp.filter_observed_options(raw, spot, expiry_registry=reg, strict=True)
    pd.testing.assert_frame_equal(got.reset_index(drop=True), want, check_dtype=False, check_exact=True)
    assert len(quarantined) == 1
    assert int(quarantined.iloc[0]["ts"]) == int(spot.iloc[5]["ts"])
    assert (got["fill_source"] == "REAL").all()
    assert (got["estimated"] == False).all()  # noqa: E712


def test_filter_observed_options_fails_closed_without_verified_expiry() -> None:
    spot, raw = _spot_and_raw()
    with pytest.raises(cp.UnverifiedExpiryError):
        cp.filter_observed_options(raw, spot, expiry_registry={}, strict=True)


def test_rollover_uses_dated_contract(tmp_path) -> None:
    # Two sessions spanning a holiday & rollover: 2026-03-10 (expiry day, lot=65, step=50, tick=0.05)
    # and 2026-03-12 (after 2026-03-11 holiday, next expiry 2026-03-17, lot=50, step=100, tick=0.10).
    base1 = int(datetime(2026, 3, 10, 9, 15, tzinfo=IST).timestamp())
    base2 = int(datetime(2026, 3, 12, 9, 15, tzinfo=IST).timestamp())
    spot = pd.DataFrame(
        [
            {"ts": base1, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 100.0},
            {"ts": base2, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0, "volume": 100.0},
        ]
    )
    # Include weekly/monthly overlap, two underlyings, identical duplicate, CALL/PUT normalization.
    rows = [
        {"ts": base1, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CALL", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "spot": 25000.0, "iv": 15.0, "oi": 1000.0},
        # Identical duplicate from another rel_strike offset -> collapses safely.
        {"ts": base1, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 1, "strike": 25000.0, "opt_type": "CE", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "spot": 25000.0, "iv": 15.0, "oi": 1000.0},
        # Monthly overlap at same strike & timestamp -> distinct expiry MUST stay separate!
        {"ts": base1, "underlying": "NIFTY", "expiry_flag": "MONTH", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 200.0, "high": 202.0, "low": 198.0, "close": 200.0, "volume": 40.0, "spot": 25000.0, "iv": 16.0, "oi": 2000.0},
        # Different underlying at same strike & timestamp -> MUST stay separate!
        {"ts": base1, "underlying": "BANKNIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 300.0, "high": 305.0, "low": 295.0, "close": 302.0, "volume": 20.0, "spot": 25000.0, "iv": 18.0, "oi": 500.0},
        # Post-holiday rolled session
        {"ts": base2, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 120.0, "high": 122.0, "low": 118.0, "close": 121.0, "volume": 60.0, "spot": 25000.0, "iv": 14.0, "oi": 1500.0},
    ]
    # Shuffle rows intentionally.
    raw = pd.DataFrame([rows[3], rows[2], rows[4], rows[1], rows[0]])
    reg = cp.load_expiry_registry(
        [
            cp.ExpiryVerification("2026-03-10", "NIFTY", "WEEK", 1, "2026-03-10", "VERIFIED", "nse_bhavcopy", "ref-w1"),
            cp.ExpiryVerification("2026-03-10", "NIFTY", "MONTH", 1, "2026-03-30", "VERIFIED", "nse_bhavcopy", "ref-m1"),
            cp.ExpiryVerification("2026-03-10", "BANKNIFTY", "WEEK", 1, "2026-03-10", "VERIFIED", "nse_bhavcopy", "ref-bn1"),
            cp.ExpiryVerification("2026-03-12", "NIFTY", "WEEK", 1, "2026-03-17", "VERIFIED", "nse_bhavcopy", "ref-w2"),
        ]
    )
    terms_csv = tmp_path / "terms.csv"
    pd.DataFrame(
        [
            {"session_ist": "2026-03-10", "underlying": "NIFTY", "expiry": "2026-03-10", "strike": "25000", "opt_type": "CE", "lot_size": "65", "tick_size": "0.05", "strike_step": "50", "evidence_ref": "circ-1"},
            {"session_ist": "2026-03-10", "underlying": "NIFTY", "expiry": "2026-03-30", "strike": "25000", "opt_type": "CE", "lot_size": "65", "tick_size": "0.05", "strike_step": "50", "evidence_ref": "circ-1"},
            {"session_ist": "2026-03-10", "underlying": "BANKNIFTY", "expiry": "2026-03-10", "strike": "25000", "opt_type": "CE", "lot_size": "30", "tick_size": "0.05", "strike_step": "100", "evidence_ref": "circ-bn"},
            {"session_ist": "2026-03-12", "underlying": "NIFTY", "expiry": "2026-03-17", "strike": "25000", "opt_type": "CE", "lot_size": "50", "tick_size": "0.10", "strike_step": "100", "evidence_ref": "circ-2"},
        ]
    ).to_csv(terms_csv, index=False)
    terms = cp.load_contract_terms(terms_csv)

    view, _ = cp.build_verified_option_view(raw, spot, expiry_registry=reg, contract_terms=terms, strict=True)
    assert len(view) == 4
    w1 = view.loc[(view["underlying"] == "NIFTY") & (view["expiry"] == "2026-03-10")].iloc[0]
    m1 = view.loc[(view["underlying"] == "NIFTY") & (view["expiry"] == "2026-03-30")].iloc[0]
    bn = view.loc[view["underlying"] == "BANKNIFTY"].iloc[0]
    w2 = view.loc[(view["underlying"] == "NIFTY") & (view["expiry"] == "2026-03-17")].iloc[0]
    assert (w1["close"], int(w1["lot_size"]), float(w1["tick_size"])) == (100.0, 65, 0.05)
    assert (m1["close"], int(m1["lot_size"])) == (200.0, 65)
    assert (bn["close"], int(bn["lot_size"])) == (302.0, 30)
    assert (w2["close"], int(w2["lot_size"]), float(w2["tick_size"]), int(w2["strike_step"])) == (121.0, 50, 0.10, 100)

    # Duplicate terms key or invalid evidence fails closed.
    bad_terms = tmp_path / "bad_terms.csv"
    pd.DataFrame(
        [
            {"session_ist": "2026-03-10", "underlying": "NIFTY", "expiry": "2026-03-10", "strike": "25000", "opt_type": "CE", "lot_size": "65", "tick_size": "0.05", "strike_step": "50", "evidence_ref": "assumed"},
        ]
    ).to_csv(bad_terms, index=False)
    with pytest.raises(cp.UnverifiedExpiryError):
        cp.load_contract_terms(bad_terms)


def test_missing_locked_strike_is_incomplete(tmp_path) -> None:
    # Held contract leaves rolling band mid-window -> coverage reports incomplete, not ready!
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    closes = [25000.0] * 15 + [25020.0] + [25025.0] * 4
    spot = pd.DataFrame(
        [
            {"ts": base + i * 60, "open": c, "high": c + 2.0, "low": c - 2.0, "close": c, "volume": 100.0}
            for i, c in enumerate(closes)
        ]
    )
    # Candidate chooses 25000 CE at bar 15 (entry bar 16), drop bar 17 so contract disappears mid-hold!
    raw = pd.DataFrame(
        [
            {"ts": base + i * 60, "underlying": "NIFTY", "expiry_flag": "WEEK", "expiry_code": 1, "rel_strike": 0, "strike": 25000.0, "opt_type": "CE", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 50.0, "spot": 25000.0, "iv": 15.0, "oi": 1000.0}
            for i in range(len(closes))
            if i != 17
        ]
    )
    reg = cp.load_expiry_registry(
        [
            cp.ExpiryVerification("2026-03-09", "NIFTY", "WEEK", 1, "2026-03-10", "VERIFIED", "nse_bhavcopy", "ref-1"),
        ]
    )
    cands = cp.generate_candidate_signals(
        spot,
        strategies={"test": lambda session: [
            SpotSignal(int(session.ts.iloc[15]), 1, "CE", 25000, 25020, 24998, 25064, "test")
        ]},
        exit_at="09:34",
        square_off_cutoff="09:35",
        entry_until="09:33",
        expiry_registry=reg,
    )
    assert len(cands) == 1
    rep, summary = cp.build_coverage_report(cands, raw, spot, expiry_registry=reg)
    assert bool(rep.iloc[0]["continuous_available"]) is False
    assert bool(rep.iloc[0]["ready_for_backtest"]) is False
    assert summary["ready_for_backtest"] == 0

    # Also verify `data prepare` CLI in diagnostic mode (missing registry -> exit 1, writes reports, no DB writes).
    import duckdb
    from prism.app import main

    db_path = tmp_path / "m.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT 'NIFTY' AS underlying, * FROM spot")
    out_dir = tmp_path / "prep_out"
    rc = main(
        [
            "data",
            "prepare",
            "--database",
            str(db_path),
            "--start",
            "2026-03-09",
            "--end",
            "2026-03-09",
            "--config",
            str(cp.Path(__file__).resolve().parents[2] / "config" / "execution.yaml"),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 1
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "coverage.json").is_file()
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["plugin_evidence"] is True
    assert "strategies" not in manifest
    assert manifest["status"] == "DIAGNOSTIC_NO_EXPIRY_REGISTRY"
    # Refuses overwriting existing dir with exit code 2.
    rc2 = main(
        [
            "data",
            "prepare",
            "--database",
            str(db_path),
            "--start",
            "2026-03-09",
            "--end",
            "2026-03-09",
            "--config",
            str(cp.Path(__file__).resolve().parents[2] / "config" / "execution.yaml"),
            "--out",
            str(out_dir),
        ]
    )
    assert rc2 == 2


def test_build_verified_option_view_extra_columns_preserves_selected_row_and_empty_schema(tmp_path) -> None:
    spot, raw = _spot_and_raw()
    # Add duplicate row for bar 0 at rel_strike=1 with identical OHLC but different oi/iv.
    dup = raw.iloc[[0]].copy()
    dup["rel_strike"] = 1
    dup["spot"] = 24950.0
    dup["oi"] = 9999.0
    dup["iv"] = 99.0
    dup["opt_type"] = " call "
    combined_raw = pd.concat([dup, raw], ignore_index=True)

    reg = cp.load_expiry_registry(
        [
            cp.ExpiryVerification(
                "2026-03-09", "NIFTY", "WEEK", 1, "2026-03-10", "VERIFIED", "nse_bhavcopy", "ref-1"
            )
        ]
    )
    terms_csv = tmp_path / "terms.csv"
    pd.DataFrame(
        [
            {
                "session_ist": "2026-03-09",
                "underlying": "NIFTY",
                "expiry": "2026-03-10",
                "strike": "25000",
                "opt_type": "CE",
                "lot_size": "65",
                "tick_size": "0.05",
                "strike_step": "50",
                "evidence_ref": "circ-1",
            }
        ]
    ).to_csv(terms_csv, index=False)
    terms = cp.load_contract_terms(terms_csv)

    # Default schema unchanged (no oi/iv).
    base_view, _ = cp.build_verified_option_view(
        combined_raw, spot, expiry_registry=reg, contract_terms=terms, strict=True
    )
    assert "oi" not in base_view.columns and "iv" not in base_view.columns

    # Opt-in extra_columns preserves oi/iv from smallest abs(rel_strike) row (rel_strike=0).
    ext_view, _ = cp.build_verified_option_view(
        combined_raw,
        spot,
        expiry_registry=reg,
        contract_terms=terms,
        strict=True,
        extra_columns=("oi", "iv"),
    )
    first = ext_view.loc[ext_view["ts"] == int(spot.iloc[0]["ts"])].iloc[0]
    assert (float(first["oi"]), float(first["iv"])) == (1000.0, 15.0)

    # Empty input preserves requested extra columns.
    empty_view, _ = cp.build_verified_option_view(
        pd.DataFrame(),
        spot,
        expiry_registry=reg,
        contract_terms=terms,
        strict=True,
        extra_columns=("oi", "iv"),
    )
    assert empty_view.empty
    assert list(empty_view.columns[-2:]) == ["oi", "iv"]

    # Overlapping, duplicate, or missing extra column names are rejected.
    with pytest.raises(ValueError):
        cp.filter_observed_options(raw, spot, expiry_registry=reg, extra_columns=("close",))
    with pytest.raises(ValueError):
        cp.filter_observed_options(raw, spot, expiry_registry=reg, extra_columns=("oi", "oi"))
    with pytest.raises(ValueError):
        cp.filter_observed_options(raw, spot, expiry_registry=reg, extra_columns=("missing_col",))


def test_filter_observed_options_normalizes_opt_type_before_conflict_check() -> None:
    spot, raw = _spot_and_raw()
    conflict = raw.iloc[[0]].copy()
    conflict["opt_type"] = " call "
    conflict["close"] = 101.0
    reg = cp.load_expiry_registry(
        [
            cp.ExpiryVerification(
                "2026-03-09", "NIFTY", "WEEK", 1, "2026-03-10", "VERIFIED", "nse_bhavcopy", "ref-1"
            )
        ]
    )
    with pytest.raises(ValueError, match="Conflicting duplicate OHLC"):
        cp.filter_observed_options(
            pd.concat([raw.iloc[[0]], conflict], ignore_index=True),
            spot,
            expiry_registry=reg,
            strict=True,
        )


@pytest.mark.parametrize(
    ("setting", "error"),
    [
        ("strategies: []", "strategies"),
        ("execution: {brokerage_per_order: true}", "brokerage_per_order"),
        ("execution: {slippage_ticks: -1}", "slippage_ticks"),
        ("execution: {brokerage_per_order: -1}", "brokerage_per_order"),
        ("execution: {entry_until: '15:04'}", "entry_until"),
        ("routes: {shadow: {orders_allowed: true}}", "orders_allowed"),
        ("routes: {analyzer: {live_enabled: true}}", "live_enabled"),
        ("routes: {analyzer: {mode_expected: live}}", "mode_expected"),
    ],
)
def test_execution_config_rejects_strategy_definitions_and_invalid_settings(tmp_path, setting, error):
    config = tmp_path / "execution.yaml"
    config.write_text(f"mode_expected: sandbox\naccount: {{capital: 50000}}\n{setting}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_execution_config(config)


@pytest.mark.parametrize(
    ("mode", "capital", "error"),
    [("live", "50000", "sandbox"), ("sandbox", "true", "capital"), ("sandbox", ".inf", "capital")],
)
def test_execution_config_validates_account(tmp_path, mode, capital, error):
    config = tmp_path / "execution.yaml"
    config.write_text(f"mode_expected: {mode}\naccount: {{capital: {capital}}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_execution_config(config)
