"""Regression tests locking in all historical parity and accounting blockers from the 2026-12-21 review."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from prism.backtest.portfolio import OrbStrategy, run_portfolio_backtest
from prism.backtest.runner import run_spot_backtest
from probe_native_options import IST
from tests.probes.test_native_options import ATM, fixture, run as native_run

_IST = timezone(timedelta(hours=5, minutes=30))


def _epoch(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.assign(ts=[int(t.timestamp()) for t in frame.index]).reset_index(drop=True)


def _session(day_str: str, closes: list[float]) -> pd.DataFrame:
    y, m, d = map(int, day_str.split("-"))
    base = int(datetime(y, m, d, 9, 15, tzinfo=_IST).timestamp())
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
    price: float = 110.0,
    underlying: str = "NIFTY",
) -> pd.DataFrame:
    rows = []
    for _, row in spot_df.iterrows():
        rows.append(
            {
                "ts": int(row["ts"]),
                "underlying": underlying,
                "expiry": expiry,
                "open": price,
                "high": price + 2.0,
                "low": max(0.05, price - 2.0),
                "close": price,
                "volume": 50.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "REAL",
                "estimated": False,
            }
        )
    return pd.DataFrame(rows)


def test_controlled_orb_trade_parity_across_standalone_portfolio_and_native() -> None:
    s, p = fixture()
    spot = _epoch(s)
    opts = _epoch(p).assign(underlying="NIFTY", expiry="2026-03-10", strike=25000, opt_type="CE")
    orb = OrbStrategy("Orb", "NIFTY", "2026-03-10")

    standalone = run_spot_backtest(spot, opts, capital=10000, slippage_ticks=0)
    portfolio = run_portfolio_backtest(spot, opts, [orb], capital=10000, slippage_ticks=0, exit_mode="spot")
    native, _ = native_run(s, p, {ATM: p})

    nt = native.trades.iloc[0]
    expected_entry_ts = int(s.index[16].timestamp())
    expected_exit_ts = int(s.index[17].timestamp())

    for summary in (standalone, portfolio):
        assert len(summary.all_trades) == 1
        t = summary.all_trades[0]
        assert t["entry_ts"] == expected_entry_ts
        assert t["exit_ts"] == expected_exit_ts
        assert t["exit_reason"] == "stop"
        assert t["gross_pnl"] == pytest.approx(float(nt.gross_pnl_rupees))
        assert t["gross_pnl"] == -325.0
        assert t["net_pnl"] == pytest.approx(float(nt.net_pnl_rupees), abs=0.02)

    # Same 09:31 entry / 09:32 exit with 2 adverse ₹0.05 ticks per side: 110.10 -> 104.90 = -338.00 gross.
    slipped = run_portfolio_backtest(spot, opts, [orb], capital=10000, slippage_ticks=2, exit_mode="spot")
    assert len(slipped.all_trades) == 1
    st = slipped.all_trades[0]
    assert st["entry_price"] == pytest.approx(110.10)
    assert st["exit_price"] == pytest.approx(104.90)
    assert st["gross_pnl"] == pytest.approx(-338.0)
    assert st["slippage_embedded"] == pytest.approx(13.0)


def test_mutating_future_bar_low_cannot_change_opening_buy() -> None:
    strats = [
        OrbStrategy(name, "NIFTY", "2026-03-10", range_minutes=n, exit_at="09:39")
        for name, n in [("A", 15), ("B", 17)]
    ]
    outcomes = []
    for low in (25018.0, 24990.0):
        s = _session("2026-03-09", [25000.0] * 15 + [25020.0] * 2 + [25024.0] * 8)
        s.loc[18, "low"] = low
        o = _opts(s, 25000.0, "CE", price=100.0)
        r = run_portfolio_backtest(s, o, strats, capital=10000, slippage_ticks=0)
        b_entered = any(t["strategy"] == "B" for t in r.all_trades) or any(
            u["strategy"] == "B" for u in r.unresolved_positions
        )
        b_rej = [rej["reason"] for rej in r.rejected_signals if rej["strategy"] == "B"]
        outcomes.append((b_entered, b_rej))

    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] is False
    assert outcomes[0][1] == ["insufficient_capital"]


def test_adding_flat_next_session_does_not_change_unresolved_pnl() -> None:
    s, p = fixture()
    spot = _epoch(s)
    opts = _epoch(p).assign(underlying="NIFTY", expiry="2026-03-10", strike=25000, opt_type="CE")
    orb = OrbStrategy("Orb", "NIFTY", "2026-03-10")

    # Truncate options right after entry bar 16 -> position stays unresolved.
    r1 = run_portfolio_backtest(spot, opts.iloc[:17], [orb], capital=10000, slippage_ticks=0)
    day2 = spot.iloc[:15].copy()
    day2["ts"] = day2["ts"] + 86400
    r2 = run_portfolio_backtest(pd.concat([spot, day2], ignore_index=True), opts.iloc[:17], [orb], capital=10000, slippage_ticks=0)

    assert r1.session_incomplete is True
    assert r2.session_incomplete is True
    assert r1.net_pnl == r2.net_pnl
    assert r1.closing_wealth == r2.closing_wealth
    assert len(r2.unresolved_positions) == 1


def test_entry_coverage_reports_missing_entry_separately_from_closed_coverage() -> None:
    s = _session("2026-03-09", [25000.0] * 15 + [25020.0] * 2 + [25024.0] * 8)
    o = _opts(s, 25000.0, "CE", price=100.0)
    # Strategy A fires at bar 15 (fills bar 16 -> present), Strategy B fires at bar 17 (fills bar 18 -> dropped!).
    strats = [
        OrbStrategy("A", "NIFTY", "2026-03-10", range_minutes=15, exit_at="09:39"),
        OrbStrategy("B", "NIFTY", "2026-03-10", range_minutes=17, exit_at="09:39"),
    ]
    r = run_portfolio_backtest(s, o.drop(index=18), strats, capital=50000, slippage_ticks=0)
    assert r.real_coverage_pct == 100.0
    assert r.data_quality["eligible_attempts"] == 2
    assert r.data_quality["priceable_entries"] == 1
    assert r.data_quality["missed_entries"] == 1
    assert r.data_quality["entry_coverage_pct"] == 50.0


def test_exit_waits_for_next_real_open_and_tracks_delayed_exit() -> None:
    s, p = fixture()
    spot = _epoch(s)
    opts = _epoch(p).assign(underlying="NIFTY", expiry="2026-03-10", strike=25000, opt_type="CE")
    # Drop exit bar 17 (09:32 open) -> must delay to bar 18 (09:33 open, price=110)!
    r = run_portfolio_backtest(spot, opts.drop(index=17), [OrbStrategy("Orb", "NIFTY", "2026-03-10")], capital=10000, slippage_ticks=0, exit_mode="spot")
    assert len(r.all_trades) == 1
    assert r.all_trades[0]["exit_ts"] == int(s.index[18].timestamp())
    assert r.all_trades[0]["exit_price"] == 110.0
    assert r.data_quality["delayed_exits"] == 1

    # Replace exit bar 17 with B76_SYNTH -> must NOT fill on synthetic bar; delays to bar 18!
    synth_opts = opts.copy()
    synth_opts.loc[17, ["fill_source", "estimated"]] = ["B76_SYNTH", True]
    r_synth = run_portfolio_backtest(spot, synth_opts, [OrbStrategy("Orb", "NIFTY", "2026-03-10")], capital=10000, slippage_ticks=0, exit_mode="spot")
    assert len(r_synth.all_trades) == 1
    assert r_synth.all_trades[0]["exit_ts"] == int(s.index[18].timestamp())
    assert r_synth.data_quality["synthetic_exclusions"] >= 1


def test_zero_volume_option_skipped_in_portfolio_and_native_probe() -> None:
    s, p = fixture()
    spot = _epoch(s)
    opts = _epoch(p).assign(underlying="NIFTY", expiry="2026-03-10", strike=25000, opt_type="CE")
    opts.loc[16, "volume"] = 0.0
    r = run_portfolio_backtest(spot, opts, [OrbStrategy("Orb", "NIFTY", "2026-03-10")], capital=10000, slippage_ticks=0)
    assert len(r.all_trades) == 0
    assert r.data_quality["zero_volume_skipped"] == 1

    no_vol = p.copy()
    no_vol.iloc[16, no_vol.columns.get_loc("volume")] = 0
    nr, events = native_run(s, p, {ATM: no_vol})
    assert len(nr.trades) == 0
    assert any(ev[2] == "miss" for ev in events)


def test_native_probe_handles_spot_index_named_ts() -> None:
    s, p = fixture()
    nr, _ = native_run(s.rename_axis("ts"), p, {ATM: p})
    assert len(nr.trades) == 1


@pytest.mark.parametrize("limits", [{"max_daily_loss": 100}, {"max_trades_per_day": 1}])
def test_configured_limits_cost_and_incomplete_ranking(limits):
    from prism.backtest.reporting import build_comparison_report
    spot, options = map(_epoch, fixture())
    options = options.assign(underlying="NIFTY", expiry="2026-03-10", strike=25000, opt_type="CE")
    spot.loc[18, ["open","high","low","close"]] = [25000,25002,24998,25000]
    spot.loc[20, "low"] = 24990
    strategy = OrbStrategy("orb", "NIFTY", "2026-03-10", brokerage_per_order=0, **limits)
    def replay(data):
        return run_portfolio_backtest(spot, data, [strategy], capital=50000, slippage_ticks=0, exit_mode="spot")
    result = replay(options)
    assert len(result.all_trades) == 1
    assert result.all_trades[0]["brokerage"] == 0
    assert any(r["reason"] in ("loss_limit", "trade_limit") for r in result.rejected_signals)
    options.loc[16, "open"] = float("nan")
    report = build_comparison_report({"orb": replay(options)}, min_trades_for_decision=1)
    assert report.ranking is None
