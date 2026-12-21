"""Regression coverage for multi-session, multi-strategy portfolio replay."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from prism.backtest.portfolio import (
    EmaBreakoutStrategy,
    OrbStrategy,
    PortfolioSummary,
    run_portfolio_backtest,
)
from prism.core.ema import evaluate_ema_crossover

IST = timezone(timedelta(hours=5, minutes=30))
_SRC = Path(__file__).resolve().parents[2] / "src" / "prism"


def _session(day_str: str, closes: list[float]) -> pd.DataFrame:
    y, m, d = map(int, day_str.split("-"))
    base = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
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


def _opts(spot_df: pd.DataFrame, strike: float, side: str, *, expiry: str = "2026-03-10", price: float = 100.0, underlying: str = "NIFTY") -> pd.DataFrame:
    rows = []
    for i, row in spot_df.iterrows():
        p = price + (i % 30) * 0.5
        rows.append(
            {
                "ts": int(row["ts"]),
                "underlying": underlying,
                "expiry": expiry,
                "open": p,
                "high": p + 2.0,
                "low": max(0.05, p - 2.0),
                "close": p,
                "volume": 50.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "REAL",
                "estimated": False,
            }
        )
    return pd.DataFrame(rows)


def test_simultaneous_requests_produce_one_deterministic_rejection() -> None:
    # Both ORB strategies trigger on bar 15 (close 25020 -> strike 25000 CE), fill bar 16 (~108 * 65 = 7020 each).
    # Capital 10,000 fits ONE trade (7,020), NOT two (14,040)!
    closes = [25000.0] * 15 + [25020.0, 25025.0, 25030.0, 25040.0, 25050.0, 25055.0, 25050.0, 25045.0, 25040.0, 25035.0]
    spot = _session("2026-03-09", closes)
    opts = _opts(spot, 25000.0, "CE", price=100.0)

    s1 = OrbStrategy(name="orb_alpha", underlying="NIFTY", expiry="2026-03-10", exit_at="09:39", range_minutes=15, lots=1, lot_size=65)
    s2 = OrbStrategy(name="orb_beta", underlying="NIFTY", expiry="2026-03-10", exit_at="09:39", range_minutes=15, lots=1, lot_size=65)

    res = run_portfolio_backtest(spot, opts, [s1, s2], capital=10000.0)
    assert isinstance(res, PortfolioSummary)
    assert len(res.trades_by_strategy["orb_alpha"]) == 1
    assert len(res.trades_by_strategy["orb_beta"]) == 0
    assert len(res.all_trades) == 1
    assert any(r["strategy"] == "orb_beta" and r["reason"] == "insufficient_capital" for r in res.rejected_signals)
    assert res.performance is not None


def test_multi_session_continuous_equity_and_daily_reset() -> None:
    day1_closes = [25000.0] * 15 + [25020.0, 25030.0, 25040.0, 25050.0, 25045.0, 25040.0, 25035.0, 25030.0, 25025.0, 25020.0]
    day2_closes = [25200.0] * 15 + [25180.0, 25170.0, 25160.0, 25150.0, 25155.0, 25160.0, 25165.0, 25170.0, 25175.0, 25180.0]
    d1 = _session("2026-03-09", day1_closes)
    d2 = _session("2026-03-10", day2_closes)
    spot = pd.concat([d1, d2], ignore_index=True)

    opts = pd.concat(
        [
            _opts(d1, 25000.0, "CE", expiry="2026-03-10", price=100.0),
            _opts(d2, 25200.0, "PE", expiry="2026-03-10", price=90.0),
        ],
        ignore_index=True,
    )

    orb = OrbStrategy(name="orb_multi", underlying="NIFTY", expiry="2026-03-10", exit_at="09:39", range_minutes=15, lots=1, lot_size=65)
    # Date-specific lot sizes: day 1 uses 65, day 2 uses 50!
    res = run_portfolio_backtest(
        spot,
        opts,
        [orb],
        capital=100000.0,
        lot_sizes_by_date={"2026-03-09": 65, "2026-03-10": 50},
    )
    assert len(res.all_trades) == 2
    assert res.all_trades[0]["opt_type"] == "CE" and res.all_trades[0]["qty"] == 65
    assert res.all_trades[1]["opt_type"] == "PE" and res.all_trades[1]["qty"] == 50
    assert res.sessions_processed == 2
    assert res.performance is not None
    # Continuous equity: closing wealth equals opening + sum(net_pnl)
    expected_close = 100000.0 + sum(t["net_pnl"] for t in res.all_trades)
    assert res.closing_wealth == pytest.approx(expected_close, abs=0.02)


def test_two_distinct_strategies_attributed_independently() -> None:
    closes = [25000.0] * 15 + [25015.0, 25025.0, 25035.0, 25045.0, 25055.0, 25060.0, 25065.0, 25070.0, 25075.0, 25080.0]
    spot = _session("2026-03-09", closes)
    opts = pd.concat(
        [
            _opts(spot, 25000.0, "CE", expiry="2026-03-10", price=100.0),
            _opts(spot, 25050.0, "CE", expiry="2026-03-10", price=80.0),
        ],
        ignore_index=True,
    )
    ema_sigs = evaluate_ema_crossover(spot, fast=3, slow=7, exit_at="09:39", square_off_cutoff="15:10", step=50, strike_offset=0)
    assert len(ema_sigs) >= 1

    s_orb = OrbStrategy(name="orb", underlying="NIFTY", expiry="2026-03-10", exit_at="09:39", range_minutes=15, lots=1, lot_size=65)
    s_ema = EmaBreakoutStrategy(name="ema_3_7", underlying="NIFTY", expiry="2026-03-10", fast=3, slow=7, exit_at="09:39", lots=1, lot_size=65)

    combined = run_portfolio_backtest(spot, opts, [s_orb, s_ema], capital=200000.0)
    assert set(combined.trades_by_strategy.keys()) == {"orb", "ema_3_7"}
    assert len(combined.trades_by_strategy["orb"]) >= 1
    assert len(combined.trades_by_strategy["ema_3_7"]) >= 1
    assert combined.performance is not None


def test_core_ema_uses_indicators_wrapper_only() -> None:
    ema_path = _SRC / "core" / "ema.py"
    tree = ast.parse(ema_path.read_text(encoding="utf-8"), filename=str(ema_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith("openalgo"), f"Direct openalgo import {a.name} in core/ema.py"
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("openalgo"), f"Direct openalgo import {node.module} in core/ema.py"


def test_one_lot_affordability_fails_with_100_rupees_and_no_future_cash() -> None:
    closes = [25000.0] * 15 + [25020.0, 25025.0, 25030.0, 25035.0, 25040.0]
    spot = _session("2026-03-09", closes)
    opts = _opts(spot, 25000.0, "CE", price=100.0)
    orb = OrbStrategy(name="orb_poor", underlying="NIFTY", expiry="2026-03-10", exit_at="09:34")
    res = run_portfolio_backtest(spot, opts, [orb], capital=100.0, slippage_ticks=0)
    assert res.all_trades == []
    assert any(r["reason"] == "insufficient_capital" for r in res.rejected_signals)
    assert res.closing_wealth == 100.0


def test_dated_lot_and_tick_from_option_rows() -> None:
    closes = [25000.0] * 15 + [25020.0, 25020.0, 25020.0, 25020.0, 25020.0]
    spot = _session("2026-03-09", closes)
    spot.loc[16, "low"] = 24990.0
    opts = _opts(spot, 25000.0, "CE", price=100.0)
    opts["open"] = 110.0
    opts["high"] = 112.0
    opts["low"] = 108.0
    opts["close"] = 110.0
    opts.loc[17, ["open", "high", "low", "close"]] = [105.0, 106.0, 104.0, 105.0]
    opts["lot_size"] = 50
    opts["tick_size"] = 0.10
    orb = OrbStrategy(name="orb_dated", underlying="NIFTY", expiry="2026-03-10", lot_size=65)
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=2)
    assert len(res.all_trades) == 1
    t = res.all_trades[0]
    assert t["qty"] == 50
    assert t["entry_price"] == pytest.approx(110.20)
    assert t["exit_price"] == pytest.approx(104.80)
    assert t["gross_pnl"] == pytest.approx((104.80 - 110.20) * 50)
    assert res.daily_reconciliation[0]["residual"] == 0.0
    assert res.decisions[0]["decision_id"]


def test_missing_mark_emits_unknown_equity_and_fee_reservation_enforced() -> None:
    closes = [25000.0] * 15 + [25020.0, 25020.0, 25020.0, 25020.0, 25020.0]
    spot = _session("2026-03-09", closes)
    spot.loc[18, "low"] = 24990.0
    opts = _opts(spot, 25000.0, "CE", price=100.0)
    opts["open"] = 100.0
    opts["high"] = 102.0
    opts["low"] = 98.0
    opts["close"] = 100.0
    # Drop bar 17 mark while holding (entered bar 16, exit bar 19).
    opts_gap = opts.drop(index=17).reset_index(drop=True)
    orb = OrbStrategy(name="orb_mark", underlying="NIFTY", expiry="2026-03-10", exit_at="09:34")
    res = run_portfolio_backtest(spot, opts_gap, [orb], capital=50000.0, slippage_ticks=0)
    missing_rows = [r for r in res.equity_rows if r["mark_missing"]]
    assert len(missing_rows) >= 1
    assert missing_rows[0]["equity"] is None
    assert missing_rows[0]["marked_open"] is None
    assert res.data_quality["missing_marks"] >= 1

    # Capital fits exact premium (100 * 65 = 6500) but NOT premium + entry fee (~6526) -> rejected!
    res_tight = run_portfolio_backtest(spot, opts, [orb], capital=6500.0, slippage_ticks=0)
    assert res_tight.all_trades == []
    assert any(r["reason"] == "insufficient_capital" and r.get("estimated_fees", 0) > 0 for r in res_tight.rejected_signals)
