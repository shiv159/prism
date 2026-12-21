from datetime import date

from types import SimpleNamespace

import openalgo.backtest as bt
import pandas as pd
import pytest

from probe_native_options import (
    IST, IncompleteReplay, Rule, closed_spot, entry_coverage, replay,
    session_plan, signal_schedule, _adapter,
)

CLOCK = "NIFTY30MAR2625500PE"
ATM = "NIFTY10MAR2625000CE"
OTM = "NIFTY10MAR2625050CE"
NEXT = "NIFTY17MAR2625000CE"
ORB = Rule("Orb", "orb")
PAIR = (ORB, Rule("Beta", "orb", 1))


def fixture(day="2026-03-09"):
    t = pd.date_range(f"{day} 09:15", periods=375, freq="min", tz=IST)
    spot = pd.DataFrame(dict(open=25000., high=25002., low=24998., close=25000.), index=t)
    spot.loc[t[15]:, ["high", "close"]] = [25022., 25020.]
    spot.loc[t[16]:, ["open", "low"]] = [25020., 25018.]
    spot.loc[t[16], "low"] = 24990.
    prices = pd.DataFrame(dict(open=110., high=111., low=109., close=110.,
                               volume=1000, fill_source="REAL", estimated=False), index=t)
    prices.loc[t[17], ["open", "high", "low", "close"]] = [105., 106., 104., 105.]
    return spot, prices


def run(spot, prices, options, rules=(ORB,), capital=10000):
    return replay(spot, CLOCK, prices, options, {date(2026, 3, 9): date(2026, 3, 10)},
                  rules, capital)


def test_closed_prefix_and_timezone():
    s, p = fixture()
    assert closed_spot(s, s.index[2].tz_convert("UTC")).equals(s.iloc[:2])
    with pytest.raises(ValueError, match="timezone-aware"):
        run(s.tz_localize(None), p, {ATM: p})
    with pytest.raises(ValueError, match="clock"):
        run(s, p.drop(p.index[16]), {ATM: p})


def test_spot_can_end_at_cutoff_but_must_cover_last_required_minute():
    s, p = fixture()
    # The 15:09 open closes at 15:10. The separate NFO clock continues.
    short = s.loc[:"2026-03-09 15:09"]
    assert len(short) == 355
    result, events = run(short, p, {ATM: p})
    full, full_events = run(s, p, {ATM: p})
    assert events == full_events
    pd.testing.assert_frame_equal(result.trades, full.trades)
    with pytest.raises(ValueError, match="incomplete session clock or spot"):
        run(short.iloc[:-1], p, {ATM: p})


def test_entry_bar_stop_and_causal_entry():
    s, p = fixture()
    r, events = run(s, p, {ATM: p})
    assert events == [("Orb", s.index[16], "attempt", ATM), ("Orb", s.index[17], "stop", ATM)]
    trade, = r.trades.itertuples()
    assert (trade.entry_time, trade.exit_time) == (s.index[16], s.index[17])
    assert trade.gross_pnl_rupees == -325
    assert trade.net_pnl_rupees == pytest.approx(-325 - trade.costs_rupees)

    # With 2 adverse ticks per side on lot 65: 110.10 -> 104.90 = -338 gross.
    r2, _ = replay(s, CLOCK, p, {ATM: p}, {date(2026, 3, 9): date(2026, 3, 10)}, (ORB,), 10000, slippage=bt.ticks(2))
    t2, = r2.trades.itertuples()
    assert (t2.entry_price_rupees, t2.exit_price_rupees) == pytest.approx((110.10, 104.90))
    assert t2.gross_pnl_rupees == pytest.approx(-338.0)


def test_miss_and_competing_real_entry_same_open():
    s, p = fixture()
    gap = p.copy()
    gap.loc[p.index[16], ["fill_source", "estimated"]] = ["B76_SYNTH", True]
    r, events = run(s, p, {ATM: gap, OTM: p}, PAIR)
    assert ("Orb", s.index[17], "miss", ATM) in events
    assert entry_coverage(events, {ATM: gap, OTM: p}) == (1, 2)
    assert r.orders.loc[r.orders.strategy == "Orb", "status"].tolist() == ["Canceled"]
    assert r.trades.strategy.tolist() == ["Beta"]
    assert r.trades.entry_time.iloc[0] == s.index[16]
    assert r.account.margin_rupees.max() == 7150


def test_both_real_compete_for_cash():
    s, p = fixture()
    with pytest.warns(Warning, match="account_margin"):
        r, events = run(s, p, {ATM: p, OTM: p}, PAIR)
    assert entry_coverage(events, {ATM: p, OTM: p}) == (2, 2)
    assert len(r.trades) == 1
    assert r.orders.reject_code.eq("account_margin").sum() == 1
    assert ("Beta", s.index[16], "rejected:account_margin", OTM) in events


def test_exit_waits_for_real_open():
    s, p = fixture()
    r, _ = run(s, p, {ATM: p.drop(p.index[17])})
    assert r.trades.exit_time.iloc[0] == s.index[18]
    assert r.trades.exit_price_rupees.iloc[0] == 110


def test_stale_mis_square_off_cannot_count_as_a_real_exit():
    s, p = fixture()
    with pytest.raises(IncompleteReplay, match="still holds"):
        run(s, p, {ATM: p.iloc[:17]})


def test_last_signal_cannot_leave_a_submitted_entry():
    s, p = fixture()
    s.iloc[15:-2] = s.iloc[0].to_numpy()
    s.iloc[-2, s.columns.get_loc("low")] = 24998.
    r, events = run(s, p, {ATM: p})
    assert not events and r.orders.empty and r.trades.empty


@pytest.mark.parametrize("index", [345, 349])
def test_outside_entry_window_excluded_from_coverage(index):
    s, p = fixture()
    s.iloc[15:index-1] = s.iloc[0].to_numpy()
    r, events = run(s, p, {ATM: p})
    assert entry_coverage(events, {ATM: p}) == (0, 0)
    assert r.trades.empty and r.orders.empty


@pytest.mark.parametrize("kind", ["orb", "ema"])
def test_schedule_matches_closed_prefix(kind):
    s, _ = fixture()
    s.iloc[25:] = s.iloc[0].to_numpy()
    s.loc[s.index[32]:, ["low", "close"]] = [24975., 24980.]
    s["ts"] = [int(t.timestamp()) for t in s.index]
    rule = Rule("Test", kind)
    day = s.index[0].date()
    full = signal_schedule(rule, {day: s})
    assert len(full) >= 2
    for now in s.index[14:40]:
        prefix = signal_schedule(rule, {day: closed_spot(s, now)})
        assert prefix == {t: sig for t, sig in full.items() if t <= now}


@pytest.mark.parametrize("bad", [float("nan"), -1., 150.])
def test_invalid_observed_open_rejected(bad):
    s, p = fixture()
    invalid = p.copy()
    invalid.iloc[16, 0] = bad
    with pytest.raises(ValueError, match="price|ohlc"):
        run(s, p, {ATM: invalid})


def test_calendar_grid_and_historical_lot():
    grid, plan = session_plan(date(2026, 8, 3), date(2026, 8, 4))
    assert len(grid) == 385 and grid[-1].strftime("%H:%M") == "15:39"
    assert plan.lotsize == 65
    s, p = fixture("2024-03-11")
    symbol = "NIFTY14MAR2425000CE"
    r, _ = replay(s, "NIFTY28MAR2425500PE", p, {symbol: p},
                  {date(2024, 3, 11): date(2024, 3, 14)}, (ORB,), slippage=bt.ticks(2))
    trade, = r.trades.itertuples()
    assert trade.entry_units == 50
    assert (trade.entry_price_rupees, trade.exit_price_rupees) == pytest.approx((110.10, 104.90))


def test_partial_position_cancels_residual_before_exit():
    s, _ = fixture()
    s["ts"] = [int(t.timestamp()) for t in s.index]
    day = s.index[0].date()
    expiry = date(2026, 3, 10)
    sessions = {day: s}
    events = []
    adapter = _adapter(ORB, sessions, (CLOCK, ATM), {day: expiry}, events,
                       {day: session_plan(day, expiry)[1]})
    sig = signal_schedule(ORB, sessions)[s.index[16]]
    calls = []
    partial = SimpleNamespace(
        now=s.index[17], active=(ATM, sig, s.index[16]), exiting=False,
        positions={ATM: SimpleNamespace(is_flat=False)}, orders=["residual"],
        cancel=lambda order: calls.append(("cancel", order)),
        exit=lambda symbol: calls.append(("exit", symbol)),
    )
    adapter.on_bar(partial, {})
    assert calls == [("cancel", "residual"), ("exit", ATM)]


def test_rollover_and_two_strategies():
    s, p = fixture()
    expiry_s, expiry_p = fixture("2026-03-10")
    s2, p2 = fixture("2026-03-11")
    r, _ = replay(pd.concat([s, expiry_s, s2]), CLOCK, pd.concat([p, expiry_p, p2]),
                  {ATM: pd.concat([p, expiry_p]), NEXT: p2},
                  {date(2026, 3, d): date(2026, 3, 10 if d <= 10 else 17) for d in (9, 10, 11)})
    for name in ("Orb", "Ema"):
        trades = r.trades[r.trades.strategy == name]
        assert trades.symbol.tolist() == [ATM, ATM, NEXT]
        assert trades.net_pnl_rupees.sum() == pytest.approx(
            trades.gross_pnl_rupees.sum() - trades.costs_rupees.sum())
        assert not r.strategy(name).final_positions.quantity_units.ne(0).any()
    cash = 50_000
    for day, account in r.account.groupby(r.account.index.date):
        assert account.free_cash_rupees.iloc[0] == pytest.approx(cash)
        cash += r.trades.loc[r.trades.exit_time.dt.date == day, "net_pnl_rupees"].sum()
        assert account.equity_rupees.iloc[-1] == pytest.approx(cash)
        assert account.free_cash_rupees.iloc[-1] == pytest.approx(cash)
