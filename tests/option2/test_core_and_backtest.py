"""Tests for pure Spot core (P0 Fix #1), cutoffs, public-API isolation, and backtest runner (Task 4)."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from prism.backtest.runner import BacktestSummary, run_spot_backtest
from prism.core.orb import SpotSignal, evaluate_orb
from prism.core.strike import resolve_option_strike

IST = timezone(timedelta(hours=5, minutes=30))
_SRC = Path(__file__).resolve().parents[2] / "src" / "prism"


def _make_spot_session(closes: list[float]) -> pd.DataFrame:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        rows.append(
            {
                "ts": base + i * 60,
                "open": prev,
                "high": max(prev, c) + 2.0,
                "low": min(prev, c) - 2.0,
                "close": c,
                "volume": 100.0,
            }
        )
        prev = c
    return pd.DataFrame(rows)


def _make_options_for_spot(spot_df: pd.DataFrame, strike: float, side: str, *, entry_source: str = "REAL", exit_source: str = "REAL", entry_idx: int = 15, exit_idx: int | None = None) -> pd.DataFrame:
    rows = []
    for i, row in spot_df.iterrows():
        src = "REAL"
        if i == entry_idx:
            src = entry_source
        elif exit_idx is not None and i == exit_idx:
            src = exit_source
        price = 100.0 + i * 0.5
        rows.append(
            {
                "ts": int(row["ts"]),
                "open": price,
                "high": price + 2.0,
                "low": max(0.05, price - 2.0),
                "close": price,
                "volume": 50.0 if src == "REAL" else 0.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": src,
                "estimated": src != "REAL",
            }
        )
    return pd.DataFrame(rows)


def test_strike_offset_positive_is_otm_both_sides() -> None:
    assert resolve_option_strike(25000.0, 50, "CE", 2) == 25100
    assert resolve_option_strike(25000.0, 50, "PE", 2) == 24900
    assert resolve_option_strike(25000.0, 50, "CE", -1) == 24950
    assert resolve_option_strike(25000.0, 50, "PE", -1) == 25050
    assert resolve_option_strike(25000.0, 50, "CE", 0) == 25000
    assert resolve_option_strike(25000.0, 50, "PE", 0) == 25000
    # Half-step tie-break: both rights share the same ATM.
    assert resolve_option_strike(22025.0, 50, "CE", 0) == 22000
    assert resolve_option_strike(22025.0, 50, "PE", 0) == 22000


def test_rejects_cutoff_after_1510_or_exit_after_1505() -> None:
    spot = _make_spot_session([25000.0] * 25)
    with pytest.raises(ValueError):
        evaluate_orb(spot, range_minutes=15, rr=2.0, exit_at="15:06", square_off_cutoff="15:10", latch=None)
    with pytest.raises(ValueError):
        evaluate_orb(spot, range_minutes=15, rr=2.0, exit_at="15:05", square_off_cutoff="15:14", latch=None)


def test_backtest_rejects_entry_on_b76_synth_and_flags_synthetic_exit() -> None:
    # 15-min opening range around 25000, breakout up at bar 15 (09:30), then flatten at bar 25 (09:40).
    closes = [25000.0] * 15 + [25020.0, 25025.0, 25030.0, 25040.0, 25050.0, 25060.0, 25055.0, 25050.0, 25045.0, 25040.0]
    spot = _make_spot_session(closes)
    signals = evaluate_orb(spot, range_minutes=15, rr=2.0, exit_at="09:39", square_off_cutoff="15:10", latch=None)
    assert len(signals) >= 1
    assert isinstance(signals[0], SpotSignal)
    assert signals[0].side == "CE"
    strike = signals[0].strike

    # Entry signal fires on bar 15 close -> causal next-bar fill attempts bar 16!
    opt_bad_entry = _make_options_for_spot(spot, strike, "CE", entry_source="B76_SYNTH", entry_idx=16)
    summary_blocked = run_spot_backtest(
        spot, opt_bad_entry, capital=100000.0, lots=1, lot_size=65, rr=2.0, side_filter="BOTH", exit_at="09:39", square_off_cutoff="15:10", range_minutes=15
    )
    assert isinstance(summary_blocked, BacktestSummary)
    assert len(summary_blocked.all_trades) == 0
    assert len(summary_blocked.rejected_signals) == 1

    # Entry bar 16 is REAL, exit bar 24 is B76_SYNTH -> MVP forbids synthetic fills, so exit stays unresolved.
    opt_synth_exit = _make_options_for_spot(spot, strike, "CE", entry_source="REAL", exit_source="B76_SYNTH", entry_idx=16, exit_idx=24)
    summary_est = run_spot_backtest(
        spot, opt_synth_exit, capital=100000.0, lots=1, lot_size=65, rr=2.0, side_filter="BOTH", exit_at="09:39", square_off_cutoff="15:10", range_minutes=15
    )
    assert len(summary_est.all_trades) == 0
    assert len(summary_est.unresolved_positions) == 1
    assert summary_est.session_incomplete is True
    assert summary_est.real_coverage_pct is None
    assert summary_est.low_coverage is True
    assert summary_est.data_quality["synthetic_exclusions"] >= 1


def test_option_round_trip_cost_uses_contract_note() -> None:
    from prism.core.reference import option_round_trip_cost

    cost = option_round_trip_cost(100.0, 110.0, 65, trade_date="2026-03-09")
    # Verified directly against openalgo.backtest.costs.contract_note(trade_costs(...))
    assert cost == pytest.approx(59.94, abs=0.01)


def test_evaluate_orb_rejects_multi_day_dataframe() -> None:
    day1 = _make_spot_session([25000.0] * 20)
    day2 = day1.copy()
    day2["ts"] = day2["ts"] + 86400
    multi = pd.concat([day1, day2], ignore_index=True)
    with pytest.raises(ValueError):
        evaluate_orb(multi, range_minutes=15, rr=2.0, exit_at="15:05", square_off_cutoff="15:10", latch=None)


def test_no_private_openalgo_imports() -> None:
    scanned_dirs = [_SRC / "core", _SRC / "data", _SRC / "backtest"]
    for folder in scanned_dirs:
        if not folder.exists():
            continue
        for py_file in folder.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            rel = py_file.relative_to(_SRC).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        assert not (parts[0] == "openalgo" and any(p.startswith("_") for p in parts[1:])), (
                            f"Private openalgo import {alias.name} in {rel}"
                        )
                        if alias.name == "openalgo.ta" or alias.name.startswith("openalgo.ta."):
                            assert rel == "core/indicators.py", f"openalgo.ta imported in {rel}"
                        if alias.name.startswith("openalgo.backtest."):
                            if alias.name.startswith("openalgo.backtest.metrics") or alias.name.startswith("openalgo.backtest.report"):
                                assert rel in {"core/reference.py", "backtest/runner.py"}, f"{alias.name} imported in {rel}"
                            else:
                                assert rel == "core/reference.py", f"{alias.name} imported in {rel}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    parts = node.module.split(".")
                    assert not (parts[0] == "openalgo" and any(p.startswith("_") for p in parts[1:])), (
                        f"Private openalgo import {node.module} in {rel}"
                    )
                    if node.module == "openalgo" and any(a.name.startswith("_") for a in node.names):
                        raise AssertionError(f"Private openalgo import in {rel}")
                    if node.module == "openalgo.ta" or node.module.startswith("openalgo.ta."):
                        assert rel == "core/indicators.py", f"openalgo.ta imported in {rel}"
                    if node.module == "openalgo.backtest":
                        for a in node.names:
                            if a.name == "ta":
                                assert rel == "core/indicators.py"
                            elif a.name in {"metrics", "report"}:
                                assert rel in {"core/reference.py", "backtest/runner.py"}, f"openalgo.backtest.{a.name} in {rel}"
                            else:
                                assert rel == "core/reference.py", f"openalgo.backtest.{a.name} in {rel}"
                    elif node.module.startswith("openalgo.backtest."):
                        if node.module.startswith("openalgo.backtest.metrics") or node.module.startswith("openalgo.backtest.report"):
                            assert rel in {"core/reference.py", "backtest/runner.py"}, f"{node.module} imported in {rel}"
                        else:
                            assert rel == "core/reference.py", f"{node.module} imported in {rel}"
                    if node.module == "openalgo.api" or (node.module == "openalgo" and any(a.name == "api" for a in node.names)):
                        assert rel in {"live/oa.py", "hosted/analyzer.py"}, (
                            f"openalgo.api imported from unexpected module: {rel}"
                        )

def test_rms_midpoint_rounding_and_offsets():
    for spot, atm in [(25024.99, 25000), (25025, 25000), (25025.01, 25050), (25075, 25100)]:
        for offset in range(-2, 3):
            assert resolve_option_strike(spot, 50, "CE", offset) == atm + offset * 50
            assert resolve_option_strike(spot, 50, "PE", offset) == atm - offset * 50
