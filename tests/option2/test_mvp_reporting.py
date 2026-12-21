"""Tests for independent multi-strategy replay, cost breakdown, risk metrics, and decision gates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.backtest.portfolio import (
    EmaBreakoutStrategy,
    OrbStrategy,
    run_independent_backtests,
    run_portfolio_backtest,
)
from prism.backtest.reporting import (
    ComparisonReport,
    StrategyReport,
    build_comparison_report,
    build_strategy_report,
)
from prism.core.reference import option_round_trip_cost, option_round_trip_cost_breakdown

IST = timezone(timedelta(hours=5, minutes=30))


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


def _opts(
    spot_df: pd.DataFrame,
    strike: float,
    side: str,
    *,
    expiry: str = "2026-03-10",
    prices: list[float] | None = None,
    price: float = 100.0,
) -> pd.DataFrame:
    rows = []
    for i, (_, row) in enumerate(spot_df.iterrows()):
        p = prices[i] if prices is not None else price + (i % 20) * 0.5
        rows.append(
            {
                "ts": int(row["ts"]),
                "underlying": "NIFTY",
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


def test_cost_breakdown_sums_to_contract_note_total() -> None:
    info = option_round_trip_cost_breakdown(100.0, 110.0, 65, trade_date="2026-03-09")
    total = option_round_trip_cost(100.0, 110.0, 65, trade_date="2026-03-09")
    assert info["brokerage"] == pytest.approx(40.0, abs=0.01)
    assert info["statutory_charges"] > 0.0
    assert info["brokerage"] + info["statutory_charges"] == pytest.approx(total, abs=0.01)


def test_independent_backtests_match_solo_runs_exactly() -> None:
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(15)]
    spot = _session("2026-03-09", closes)
    opts = pd.concat(
        [
            _opts(spot, 25000.0, "CE", price=100.0),
            _opts(spot, 25050.0, "CE", price=80.0),
        ],
        ignore_index=True,
    )
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:44")
    ema = EmaBreakoutStrategy("ema", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:44")

    solo_orb = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=2)
    solo_ema = run_portfolio_backtest(spot, opts, [ema], capital=50000.0, slippage_ticks=2)
    both = run_independent_backtests(spot, opts, [orb, ema], capital=50000.0, slippage_ticks=2)

    assert set(both.keys()) == {"orb", "ema"}
    assert both["orb"].all_trades == solo_orb.all_trades
    assert both["orb"].net_pnl == solo_orb.net_pnl
    assert both["ema"].all_trades == solo_ema.all_trades
    assert both["ema"].net_pnl == solo_ema.net_pnl


def test_zero_denominator_ratios_return_none_and_incomplete_refuses_ranking() -> None:
    spot = _session("2026-03-09", [25000.0] * 25)
    opts = _opts(spot, 25000.0, "CE")
    orb = OrbStrategy("orb_flat", "NIFTY", "2026-03-10", exit_at="09:39")
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0)
    rep = build_strategy_report(
        "orb_flat",
        res,
        expected_sessions=1,
        strategy_version="1.0",
        parameters={"range_minutes": 15, "rr": 2.0},
        variant_count=1,
        min_trades_for_decision=10,
    )
    assert isinstance(rep, StrategyReport)
    assert rep.performance["trade_count"] == 0
    assert rep.performance["win_rate"] is None
    assert rep.performance["profit_factor"] is None
    assert rep.performance["avg_win"] is None
    assert rep.performance["avg_loss"] is None
    assert rep.performance["net_expectancy"] is None
    assert rep.decision_status == "INCONCLUSIVE"
    assert rep.live_enabled is False

    # Missing exit bar -> INCOMPLETE -> comparison refuses ranking!
    closes = [25000.0] * 15 + [25020.0] * 10
    s2 = _session("2026-03-09", closes)
    o2 = _opts(s2, 25000.0, "CE").iloc[:17]
    inc = run_portfolio_backtest(s2, o2, [orb], capital=50000.0, slippage_ticks=0)
    cmp = build_comparison_report(
        {"orb_inc": inc},
        expected_sessions=1,
        min_trades_for_decision=1,
    )
    assert isinstance(cmp, ComparisonReport)
    assert cmp.strategies["orb_inc"].decision_status == "INCOMPLETE"
    assert cmp.ranking is None
    assert cmp.live_enabled is False


def test_report_computes_costs_drawdown_reject_and_candidate_never_enables_live() -> None:
    closes = [25000.0] * 15 + [25020.0] * 10
    spot = _session("2026-03-09", closes)
    # Option rises cleanly from 100 -> 130 so net P&L is strongly positive.
    prices = [100.0] * 17 + [110.0, 115.0, 120.0, 125.0, 130.0, 130.0, 130.0, 130.0]
    opts = _opts(spot, 25000.0, "CE", prices=prices)
    orb = OrbStrategy("orb_win", "NIFTY", "2026-03-10", exit_at="09:39")
    res = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=2)

    rep_win = build_strategy_report(
        "orb_win",
        res,
        expected_sessions=1,
        min_trades_for_decision=1,
        max_drawdown_rupees_limit=5000.0,
    )
    assert rep_win.performance["net_pnl"] > 0
    assert rep_win.performance["brokerage"] == pytest.approx(40.0, abs=0.01)
    assert rep_win.performance["statutory_charges"] > 0
    assert rep_win.performance["slippage_embedded"] > 0
    assert rep_win.performance["net_pnl"] == pytest.approx(
        rep_win.performance["gross_pnl"] - rep_win.performance["total_charges"], abs=0.02
    )
    assert rep_win.decision_status == "CANDIDATE"
    assert rep_win.live_enabled is False
    assert rep_win.risk["worst_day"] == pytest.approx(rep_win.performance["net_pnl"], abs=0.02)
    assert rep_win.risk["max_drawdown_rupees"] >= 0.0
    assert len(rep_win.daily_reconciliation) == 1

    # Option falls sharply -> breaches daily loss cap -> REJECT!
    loss_prices = [100.0] * 17 + [90.0, 80.0, 70.0, 60.0, 50.0, 50.0, 50.0, 50.0]
    opts_loss = _opts(spot, 25000.0, "CE", prices=loss_prices)
    res_loss = run_portfolio_backtest(spot, opts_loss, [orb], capital=50000.0, slippage_ticks=0)
    rep_loss = build_strategy_report(
        "orb_loss",
        res_loss,
        expected_sessions=1,
        min_trades_for_decision=1,
        max_daily_loss_limit=500.0,
    )
    assert rep_loss.decision_status == "REJECT"
    assert rep_loss.live_enabled is False


def test_orb_ema_independent_replay_fills_and_costs_reconcile():
    spot = _session("2026-03-09", [25000.] * 15 + [25020. + 2 * i for i in range(15)])
    strategies = [
        OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:40"),
        EmaBreakoutStrategy("ema", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:40"),
    ]
    series = {f"NIFTY10MAR26{k}CE": _opts(spot, k, "CE") for k in (25000, 25050)}
    results = run_independent_backtests(
        spot,
        pd.concat(series.values(), ignore_index=True),
        strategies,
        capital=50000,
        slippage_ticks=2,
    )
    for name, summary in results.items():
        assert len(summary.all_trades) > 0
        for trade in summary.all_trades:
            assert trade["net_pnl"] == pytest.approx(trade["gross_pnl"] - trade["cost"], abs=0.01)
            assert trade["brokerage"] + trade["statutory_charges"] == pytest.approx(trade["cost"], abs=0.01)
            assert trade["decision_id"]
        assert summary.daily_reconciliation[0]["residual"] == 0.0


def test_incomplete_evidence_never_ranks() -> None:
    closes = [25000.0] * 15 + [25020.0] * 10
    spot = _session("2026-03-09", closes)
    opts = _opts(spot, 25000.0, "CE", price=100.0)
    orb = OrbStrategy("orb_ok", "NIFTY", "2026-03-10", exit_at="09:39")
    ema = EmaBreakoutStrategy("ema_inc", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:39")

    ok = run_portfolio_backtest(spot, opts, [orb], capital=50000.0, slippage_ticks=0)
    inc = run_portfolio_backtest(spot, opts.iloc[:17], [ema], capital=50000.0, slippage_ticks=0)
    cmp = build_comparison_report({"orb_ok": ok, "ema_inc": inc}, expected_sessions=1, min_trades_for_decision=1)
    assert cmp.ranking is None
    assert cmp.ranking_refused_reason is not None and "incomplete" in cmp.ranking_refused_reason

    cmp_missing_day = build_comparison_report({"orb_ok": ok}, expected_sessions=2, min_trades_for_decision=1)
    assert cmp_missing_day.strategies["orb_ok"].decision_status == "INCOMPLETE"
    assert cmp_missing_day.ranking is None


def test_rejected_profit_cannot_win() -> None:
    d1 = _session("2026-03-09", [25000.0] * 15 + [25020.0] * 10)
    d2 = _session("2026-03-10", [25000.0] * 15 + [25020.0] * 10)
    spot = pd.concat([d1, d2], ignore_index=True)

    p1_breach = [100.0] * 17 + [80.0] * 8
    p2_big = [100.0] * 17 + [146.0] * 8
    opts_breach = pd.concat(
        [_opts(d1, 25000.0, "CE", prices=p1_breach), _opts(d2, 25000.0, "CE", prices=p2_big)],
        ignore_index=True,
    )
    p1_clean = [100.0] * 17 + [105.0] * 8
    p2_clean = [100.0] * 17 + [106.0] * 8
    opts_clean = pd.concat(
        [_opts(d1, 25000.0, "CE", prices=p1_clean), _opts(d2, 25000.0, "CE", prices=p2_clean)],
        ignore_index=True,
    )

    strat_breach = OrbStrategy("breacher", "NIFTY", "2026-03-10", exit_at="09:39", max_daily_loss=1000.0)
    strat_clean = OrbStrategy("clean", "NIFTY", "2026-03-10", exit_at="09:39", max_daily_loss=5000.0)

    r_breach = run_portfolio_backtest(spot, opts_breach, [strat_breach], capital=50000.0, slippage_ticks=0)
    r_clean = run_portfolio_backtest(spot, opts_clean, [strat_clean], capital=50000.0, slippage_ticks=0)
    assert r_breach.net_pnl > r_clean.net_pnl

    from prism.core.registry import StrategyDefinition

    defs = {
        "breacher": StrategyDefinition(id="breacher", version="1.0", kind="orb", underlying="NIFTY", max_daily_loss=1000.0),
        "clean": StrategyDefinition(id="clean", version="1.0", kind="orb", underlying="NIFTY", max_daily_loss=5000.0),
    }
    cmp = build_comparison_report({"breacher": r_breach, "clean": r_clean}, definitions=defs, expected_sessions=2, min_trades_for_decision=1)
    assert cmp.strategies["breacher"].decision_status == "REJECT"
    assert cmp.strategies["clean"].decision_status == "CANDIDATE"
    assert cmp.ranking is not None
    assert [row["strategy"] for row in cmp.ranking] == ["clean"]


def test_contract_note_grouping_delta_and_zero_brokerage() -> None:
    from prism.core.reference import compare_contract_note_grouping, costs

    zero_info = option_round_trip_cost_breakdown(100.0, 110.0, 65, trade_date="2026-03-09", brokerage=costs.flat(0))
    assert zero_info["brokerage"] == 0.0
    assert zero_info["statutory_charges"] > 0.0
    grouped = compare_contract_note_grouping([(100.0, 110.0, 65), (105.0, 95.0, 65)], trade_date="2026-03-09")
    assert grouped["per_trade_sum"] > 0.0
    assert grouped["combined_note"] > 0.0
    assert grouped["delta"] == pytest.approx(grouped["per_trade_sum"] - grouped["combined_note"], abs=0.01)


def test_solo_batch_and_reversed_order_identical() -> None:
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(15)]
    spot = _session("2026-03-09", closes)
    opts = pd.concat([_opts(spot, 25000.0, "CE", price=100.0), _opts(spot, 25050.0, "CE", price=80.0)], ignore_index=True)
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:44")
    ema = EmaBreakoutStrategy("ema", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:44")
    fwd = run_independent_backtests(spot, opts, [orb, ema], capital=50000.0, slippage_ticks=2)
    rev = run_independent_backtests(spot, opts, [ema, orb], capital=50000.0, slippage_ticks=2)
    for name in ("orb", "ema"):
        assert fwd[name].all_trades == rev[name].all_trades
        assert fwd[name].net_pnl == rev[name].net_pnl
