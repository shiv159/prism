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
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=2, exit_mode="spot")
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


def _session_at(day_str: str, start_hm: tuple[int, int], count: int, closes: list[float] | None = None) -> pd.DataFrame:
    y, m, d = map(int, day_str.split("-"))
    base = int(datetime(y, m, d, start_hm[0], start_hm[1], tzinfo=IST).timestamp())
    vals = closes if closes is not None else [25000.0] * count
    rows = []
    prev = vals[0]
    for i, c in enumerate(vals):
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


def _flat_opts(spot_df: pd.DataFrame, strike: float, side: str, *, ohlc=(100.0, 102.0, 98.0, 100.0), expiry: str = "2026-03-10") -> pd.DataFrame:
    o, h, l, c = ohlc
    return pd.DataFrame(
        [
            {
                "ts": int(r["ts"]),
                "underlying": "NIFTY",
                "expiry": expiry,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "REAL",
                "estimated": False,
            }
            for _, r in spot_df.iterrows()
        ]
    )


def test_premium_exit_order() -> None:
    # Spot crashes on bar 17 (would trigger Spot exit), but option stays flat until target 140 on bar 19.
    closes = [25000.0] * 15 + [25020.0, 25020.0, 25020.0, 25020.0, 25020.0]
    spot = _session("2026-03-09", closes)
    spot.loc[17, "low"] = 24950.0  # Spot stop violated!
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 105.0, 95.0, 100.0))
    opts.loc[19, ["open", "high", "low", "close"]] = [105.0, 142.0, 102.0, 138.0]

    orb = OrbStrategy(name="orb_prem", underlying="NIFTY", expiry="2026-03-10", exit_at="15:05")
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res.all_trades) == 1
    t = res.all_trades[0]
    assert t["exit_reason"] == "premium_target"
    assert t["entry_price"] == pytest.approx(100.0)
    assert t["exit_price"] == pytest.approx(140.0)
    assert t["gross_pnl"] == pytest.approx(2600.0)

    # Same data in spot mode exits on bar 17 Spot stop instead!
    res_spot = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="spot")
    assert len(res_spot.all_trades) == 1
    assert res_spot.all_trades[0]["exit_reason"] == "stop"

    # Dual mode exits on whichever comes first (bar 17 Spot stop -> bar 18 open).
    res_dual = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="dual")
    assert len(res_dual.all_trades) == 1
    assert res_dual.all_trades[0]["exit_ts"] == int(spot.iloc[18]["ts"])


def test_gap_fill() -> None:
    closes = [25000.0] * 15 + [25020.0] * 6
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    # Bar 17 opens BELOW stop 80 at 72 (and swings to 85/70) -> fill at gap open 72!
    opts.loc[17, ["open", "high", "low", "close"]] = [72.0, 85.0, 70.0, 75.0]
    orb = OrbStrategy(name="orb_gap_dn", underlying="NIFTY", expiry="2026-03-10", exit_at="15:05")
    res_dn = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res_dn.all_trades) == 1
    assert res_dn.all_trades[0]["exit_reason"] == "premium_stop"
    assert res_dn.all_trades[0]["exit_price"] == pytest.approx(72.0)
    assert res_dn.all_trades[0]["gross_pnl"] == pytest.approx(-1820.0)

    # Bar 17 opens ABOVE target 140 at 148 (and also drops to 75) -> opening gap wins FIRST!
    opts_up = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    opts_up.loc[17, ["open", "high", "low", "close"]] = [148.0, 150.0, 75.0, 90.0]
    res_up = run_portfolio_backtest(spot, opts_up, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res_up.all_trades) == 1
    assert res_up.all_trades[0]["exit_reason"] == "premium_target"
    assert res_up.all_trades[0]["exit_price"] == pytest.approx(148.0)
    assert res_up.all_trades[0]["gross_pnl"] == pytest.approx(3120.0)


def test_mtm_first() -> None:
    from decimal import Decimal

    closes = [25000.0] * 15 + [25020.0] * 6
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    # With option_sl_pct=0.50 (pct stop=50) and overall_sl_mtm=2400 on 65 units:
    # MTM stop = 100 - 2400/65 = 63.0769... -> higher than 50, so MTM triggers FIRST!
    opts.loc[17, ["open", "high", "low", "close"]] = [90.0, 92.0, 62.0, 65.0]
    orb = OrbStrategy(
        name="orb_mtm",
        underlying="NIFTY",
        expiry="2026-03-10",
        exit_at="15:05",
        option_sl_pct=Decimal("0.50"),
        option_target_pct=Decimal("0.40"),
        overall_sl_mtm=Decimal("2400"),
    )
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res.all_trades) == 1
    t = res.all_trades[0]
    assert t["exit_reason"] == "overall_sl_mtm"
    assert t["exit_price"] == pytest.approx(100.0 - 2400.0 / 65.0, abs=0.05)


def test_1505_boundary() -> None:
    # Build bars from 09:15..15:09 so 15:05 cutoff is exercised directly.
    closes = [25000.0] * 15 + [25020.0] * (355 - 15)
    spot = _session_at("2026-03-09", (9, 15), 355, closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 105.0, 95.0, 100.0))
    idx_1505 = 350  # 09:15 + 350m = 15:05
    # High/low inside 15:05 would hit target/stop if improperly used!
    opts.loc[idx_1505, ["open", "high", "low", "close"]] = [108.0, 145.0, 75.0, 120.0]

    orb = OrbStrategy(name="orb_1505", underlying="NIFTY", expiry="2026-03-10", exit_at="15:05")
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res.all_trades) == 1
    t = res.all_trades[0]
    assert t["exit_reason"] == "scheduled"
    assert t["exit_ts"] == int(spot.iloc[idx_1505]["ts"])
    assert t["exit_price"] == pytest.approx(108.0)

    # Missing 15:05 bar uses 15:06 open and flags delayed exit.
    opts_delay = opts.drop(index=idx_1505).reset_index(drop=True)
    opts_delay.loc[idx_1505, ["open", "high", "low", "close"]] = [104.0, 145.0, 75.0, 110.0]  # 15:06
    res_d = run_portfolio_backtest(spot, opts_delay, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res_d.all_trades) == 1
    assert res_d.all_trades[0]["exit_reason"] == "scheduled"
    assert res_d.all_trades[0]["exit_ts"] == int(spot.iloc[idx_1505 + 1]["ts"])
    assert res_d.all_trades[0]["exit_price"] == pytest.approx(104.0)
    assert res_d.all_trades[0]["delayed_bars"] >= 1
    assert res_d.data_quality["delayed_exits"] >= 1


def test_ambiguous_bar() -> None:
    # Plan worked example: entry 100, qty 65, bar opens 100 with high 145 and low 75.
    # Stop-first gives -1300 gross; target-first gives +2600 gross.
    closes = [25000.0] * 15 + [25020.0] * 6
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    opts.loc[17, ["open", "high", "low", "close"]] = [100.0, 145.0, 75.0, 110.0]
    orb = OrbStrategy(name="orb_amb", underlying="NIFTY", expiry="2026-03-10", exit_at="15:05")

    res_sl = run_portfolio_backtest(
        spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium", fill_priority="stop_first"
    )
    assert len(res_sl.all_trades) == 1
    assert res_sl.all_trades[0]["exit_reason"] == "premium_stop"
    assert res_sl.all_trades[0]["gross_pnl"] == pytest.approx(-1300.0)
    assert res_sl.data_quality["ambiguity_count"] == 1

    res_tp = run_portfolio_backtest(
        spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium", fill_priority="target_first"
    )
    assert len(res_tp.all_trades) == 1
    assert res_tp.all_trades[0]["exit_reason"] == "premium_target"
    assert res_tp.all_trades[0]["gross_pnl"] == pytest.approx(2600.0)
    assert res_tp.data_quality["ambiguity_count"] == 1


def test_premium_replay_artifacts_include_html_and_run_manifest(tmp_path: Path) -> None:
    from prism.backtest.reporting import build_comparison_report, write_run_artifacts

    closes = [25000.0] * 15 + [25020.0] * 6
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    opts.loc[17, ["open", "high", "low", "close"]] = [100.0, 145.0, 75.0, 110.0]
    orb = OrbStrategy(name="orb_rep", underlying="NIFTY", expiry="2026-03-10", exit_at="15:05")
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    cmp = build_comparison_report({"orb_rep": res}, expected_sessions=1, min_trades_for_decision=1)
    run_dir = tmp_path / "run_html"
    write_run_artifacts(
        run_dir,
        cmp,
        manifest={"schema_version": 2, "run_id": "run_html", "exit_mode": "premium", "fill_priority": "stop_first"},
        summaries={"orb_rep": res},
    )
    html_file = run_dir / "report.html"
    manifest_file = run_dir / "run_manifest.json"
    assert html_file.is_file()
    assert manifest_file.is_file()
    html_text = html_file.read_text(encoding="utf-8")
    for expected in ("Equity", "Drawdown", "Monthly", "Expectancy", "Costs", "Exit", "Incomplete", "Ambiguity"):
        assert expected.lower() in html_text.lower()


def test_replay_uses_can_enter_budget() -> None:
    from decimal import Decimal

    # Trade 1 enters at 100 and gaps down to 50 -> realized loss ~ -3250 - charges (< -3100).
    # Signal 2 fires after Trade 1 closes; remaining budget < 2500 -> rejected by can_enter!
    closes = [25000.0] * 15 + [25020.0, 25020.0, 25020.0, 24999.0, 25020.0, 25020.0, 25020.0]
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    opts.loc[17, ["open", "high", "low", "close"]] = [50.0, 52.0, 48.0, 50.0]
    orb = OrbStrategy(
        name="orb_budget",
        underlying="NIFTY",
        expiry="2026-03-10",
        exit_at="15:05",
        max_daily_loss=5000.0,
        max_trades_per_day=2,
        overall_sl_mtm=Decimal("2400"),
        fee_reserve=Decimal("100"),
        slippage_reserve=Decimal("0"),
    )
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert len(res.all_trades) == 1
    assert res.all_trades[0]["net_pnl"] < -3100.0
    assert any(r["reason"] == "daily_budget_exhausted" for r in res.rejected_signals)


def test_review_fixes_dual_budget_cutoff_and_partition_metadata() -> None:
    from decimal import Decimal
    from prism.backtest.portfolio import run_partitioned_backtest

    # Dual mode must also enforce can_enter daily budget.
    closes = [25000.0] * 15 + [25020.0, 25020.0, 25020.0, 24999.0, 25020.0, 25020.0, 25020.0]
    spot = _session("2026-03-09", closes)
    opts = _flat_opts(spot, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    opts.loc[17, ["open", "high", "low", "close"]] = [50.0, 52.0, 48.0, 50.0]
    orb = OrbStrategy(
        name="orb_dual_budget",
        underlying="NIFTY",
        expiry="2026-03-10",
        exit_at="15:05",
        max_daily_loss=5000.0,
        max_trades_per_day=2,
        overall_sl_mtm=Decimal("2400"),
        fee_reserve=Decimal("100"),
        slippage_reserve=Decimal("0"),
    )
    r_dual = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="dual")
    assert len(r_dual.all_trades) == 1
    assert any(r["reason"] == "daily_budget_exhausted" for r in r_dual.rejected_signals)

    # Partition merge must retain exit_mode and fill_priority.
    r_part = run_partitioned_backtest(
        spot, opts, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium", fill_priority="target_first"
    )
    assert r_part.data_quality["exit_mode"] == "premium"
    assert r_part.data_quality["fill_priority"] == "target_first"

    # Past 15:10 cutoff, missing earlier exit bars cannot be silently closed by Step 3 premium exits!
    spot_late = _session_at("2026-03-09", (9, 15), 357, [25000.0] * 15 + [25020.0] * (357 - 15))  # through 15:11
    opts_late = _flat_opts(spot_late, 25000.0, "CE", ohlc=(100.0, 102.0, 98.0, 100.0))
    # Drop 15:05..15:10 (indices 350..355), hit premium stop at 15:11 (index 356)!
    opts_late = opts_late.drop(index=list(range(350, 356))).reset_index(drop=True)
    opts_late.loc[len(opts_late) - 1, ["open", "high", "low", "close"]] = [70.0, 72.0, 68.0, 70.0]
    r_late = run_portfolio_backtest(spot_late, opts_late, [orb], capital=50000.0, slippage_ticks=0, exit_mode="premium")
    assert r_late.session_incomplete is True
    assert len(r_late.unresolved_positions) == 1
