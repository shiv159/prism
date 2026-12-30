"""Contract costs, strike selection and SDK boundaries."""

import ast
from pathlib import Path

import pytest

from prism.core.strike import resolve_option_strike
_SRC = Path(__file__).resolve().parents[2] / "src" / "prism"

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


def test_option_round_trip_cost_uses_contract_note() -> None:
    from prism.core.reference import option_round_trip_cost

    cost = option_round_trip_cost(100.0, 110.0, 65, trade_date="2026-03-09")
    # Verified directly against openalgo.backtest.costs.contract_note(trade_costs(...))
    assert cost == pytest.approx(59.94, abs=0.01)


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
