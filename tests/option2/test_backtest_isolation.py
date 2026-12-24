"""Tests for core isolation and independent backtests."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from prism.backtest.portfolio import EmaBreakoutStrategy, OrbStrategy, run_independent_backtests

IST = timezone(timedelta(hours=5, minutes=30))
SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "prism"


def _bar_ts(hour: int, minute: int, day: str = "2026-03-09") -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour, minute, tzinfo=IST).timestamp())


def _spot_bar(ts: int, o: float, h: float, lo: float, c: float) -> dict:
    return {"ts": ts, "open": o, "high": h, "low": lo, "close": c, "volume": 100.0}


def test_core_and_reporting_have_zero_order_or_network_imports() -> None:
    forbidden = {"httpx", "requests", "openalgo", "oa", "direct_runner", "direct_ledger", "batch_runner", "shadow_runner"}
    checked = [
        SRC_ROOT / "core" / "bars.py",
        SRC_ROOT / "core" / "context.py",
        SRC_ROOT / "core" / "decisions.py",
        SRC_ROOT / "core" / "ema.py",
        SRC_ROOT / "core" / "orb.py",
        SRC_ROOT / "core" / "registry.py",
        SRC_ROOT / "core" / "strike.py",
        SRC_ROOT / "backtest" / "reporting.py",
    ]
    for path in checked:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert not any(tok in a.name for tok in forbidden), f"Forbidden import {a.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not any(tok in node.module for tok in forbidden), f"Forbidden import {node.module} in {path.name}"


def test_independent_replay_runs_orb_and_ema_with_isolated_balances() -> None:
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:40")
    ema = EmaBreakoutStrategy("ema", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:40")

    start = _bar_ts(9, 15)
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(12)]
    spot_rows = []
    opt_rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        ts = start + i * 60
        spot_rows.append(_spot_bar(ts, prev, max(prev, c) + 2.0, min(prev, c) - 2.0, c))
        for strike, base_px in ((25000.0, 110.0), (25050.0, 90.0)):
            px = base_px + (i - 16) * 0.5
            opt_rows.append(
                {
                    "ts": ts,
                    "underlying": "NIFTY",
                    "expiry": "2026-03-10",
                    "open": px,
                    "high": px + 2.0,
                    "low": max(0.05, px - 2.0),
                    "close": px,
                    "volume": 50.0,
                    "strike": strike,
                    "opt_type": "CE",
                    "fill_source": "REAL",
                    "estimated": False,
                }
            )
        prev = c

    results = run_independent_backtests(
        pd.DataFrame(spot_rows),
        pd.DataFrame(opt_rows),
        [orb, ema],
        capital=50000.0,
        slippage_ticks=0,
    )
    assert set(results.keys()) == {"orb", "ema"}
    assert len(results["orb"].all_trades) == 1
    assert len(results["ema"].all_trades) >= 1
    for name in ("orb", "ema"):
        srep = results[name]
        assert srep.opening_wealth == 50000.0
        assert srep.unresolved_positions == []
        assert srep.daily_reconciliation[0]["residual"] == 0.0
