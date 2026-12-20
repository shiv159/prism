"""PRISM Spot decisions on an OpenAlgo multi-symbol option portfolio."""

from datetime import timedelta, time
from math import isfinite
from dataclasses import replace
import openalgo.backtest as bt
from openalgo.backtest import costs, reference, resample
import json
import pandas as pd
from .core import Orb, exit_reason
from .history import schedule
from datetime import date


def candles(bars):
    frame = pd.DataFrame(
        [(b.open, b.high, b.low, b.close) for b in bars],
        columns=["open", "high", "low", "close"],
    )
    frame["volume"] = frame["oi"] = 0
    frame["ts_open"] = pd.DatetimeIndex([b.at for b in bars]).as_unit("ns").asi8
    frame["ts_close"] = frame.ts_open + 60_000_000_000
    aggregate = resample.resample_bars(
        frame, "5m", exchange="NSE_INDEX", source_interval="1m"
    )
    return [
        [
            pd.Timestamp(row.ts_open, tz="Asia/Kolkata").isoformat(),
            row.open,
            row.high,
            row.low,
            row.close,
        ]
        for row in aggregate.itertuples()
    ]


def performance(result):
    keys = ["net_profit", "max_drawdown", "win_rate", "profit_factor", "trades"]
    return json.loads(pd.Series({k: result.metrics.get(k) for k in keys}).to_json())


def replay(
    bars,
    quotes,
    strategies,
    *,
    capital=20000,
    lots=1,
    slip=0.05,
    loss=0,
    limit=0,
    terminal=False,
    cutoffs=None,
):
    if not strategies or len({s.name for s in strategies}) != len(strategies):
        raise ValueError("distinct strategies required")
    if (
        not isfinite(capital)
        or capital <= 0
        or type(lots) is not int
        or lots <= 0
        or not 0 <= slip <= 5
        or abs(slip * 20 - round(slip * 20)) > 1e-8
    ):
        raise ValueError("invalid sizing or tick increment")

    adapter, frames, requests, closes, starts, expiries = option_inputs(
        bars, quotes, slip, cutoffs
    )
    signals, events = [], []
    result = bt.backtest(
        [adapter(s, lots) for s in strategies],
        data=frames,
        capital=capital,
        account_capital=capital,
        account_max_daily_loss=loss or None,
        account_max_trades_per_day=limit or None,
        slippage=bt.ticks(round(slip * 20)) if slip else 0,
        costs=costs.CostModel(brokerage=costs.flat(20)),
    )
    if terminal:
        return result, frames
    for row in result.orders.dropna(subset=["reject_code"]).itertuples():
        events.append((row.strategy, row.time, "rejected"))
    # Native risk exits can suspend callbacks. Reconcile from the settled SDK ledger.
    trades = []
    for t in result.trades.itertuples():
        if pd.isna(t.exit_time) or t.entry_time.date() != t.exit_time.date():
            raise ValueError("overnight exposure")
        intent, _ = requests[t.strategy, t.entry_time]
        reason = (
            requests[t.strategy, t.exit_time][1]
            if t.exit_reason == "signal"
            else t.exit_reason
        )
        for at, action, event in [
            (t.entry_time, "enter", "enter"),
            (t.exit_time, "exit", reason),
        ]:
            events.append((t.strategy, at, event))
            signals.append(
                dict(
                    strategy=t.strategy,
                    at=at.isoformat(),
                    symbol=t.symbol,
                    spot_close=bars[closes[at]].close,
                    contract=[
                        "NIFTY",
                        str(expiries[at.date()]),
                        intent.side,
                        intent.strike,
                        int(t.entry_units),
                    ],
                    action=action,
                    reason=event,
                    stop=intent.stop,
                    target=intent.target,
                )
            )
        trades.append(
            dict(
                strategy=t.strategy,
                expiry=str(expiries[t.entry_time.date()]),
                entry=t.entry_time,
                exit=t.exit_time,
                side=intent.side,
                strike=intent.strike,
                qty=t.entry_units,
                buy=t.entry_price_rupees,
                sell=t.exit_price_rupees,
                reason=reason,
                gross=t.gross_pnl_rupees,
            )
        )
    equity = [
        dict(at=ts, cash=row.free_cash_rupees, equity=row.equity_rupees)
        for ts, row in result.account.iterrows()
    ]
    daily = []
    opening = capital
    for day in starts:
        account = result.account[result.account.index.date == day]
        if len(account) != 375 or account.iloc[-1].margin_rupees != 0:
            raise ValueError("incomplete or non-flat session")
        closing = float(account.iloc[-1].equity_rupees)
        daily.append(
            dict(
                day=str(day),
                expiry=str(expiries[day]),
                opening=opening,
                closing=closing,
                net=round(closing - opening, 2),
                trades=sum(t["entry"].date() == day for t in trades),
            )
        )
        opening = closing
    return dict(
        daily=daily,
        candles=candles(bars),
        portfolio={
            "Combined": performance(result),
            **{name: performance(part) for name, part in result.results.items()},
        },
        decisions=sorted(signals, key=lambda d: d["at"]),
        trades=trades,
        events=sorted(events, key=lambda e: e[1]),
        equity=equity,
        summary=dict(
            mode="MOCK",
            engine="OpenAlgo",
            gate="HOLD",
            starting_capital=capital,
            ending_capital=result.metrics["end_equity"],
            fees=float(result.contract_notes.charged_total.sum()) if trades else 0,
            trades=len(trades),
            order_requests=0,
        ),
    )


def option_inputs(bars, quotes, slip, cutoffs):
    if not bars or bars[0].at.time() != time(9, 15):
        raise ValueError("missing session open")
    starts = {}
    for idx, b in enumerate(bars):
        day = b.at.date()
        offset = starts.setdefault(day, idx)
        if b.at.time() != (
            bars[offset].at + timedelta(minutes=idx - offset)
        ).time() or bars[offset].at.time() != time(9, 15):
            raise ValueError("session gap")
    if len(bars) != 375 * len(starts) or list(starts.values()) != list(
        range(0, len(bars), 375)
    ):
        raise ValueError("incomplete session")
    if [str(d) for d in starts] != [
        d for d in schedule() if str(bars[0].at.date()) <= d <= str(bars[-1].at.date())
    ]:
        raise ValueError("session gap")
    expiries = {day: date.fromisoformat(schedule()[str(day)]) for day in starts}
    frames = {}
    for expiry, k, side in sorted({key[1:] for key in quotes}):
        times = [b.at for b in bars if expiries[b.at.date()] == expiry]
        if not times:
            raise ValueError("unexpected expiry")
        prices = [quotes.get((at, expiry, k, side)) for at in times]
        if not all(p is not None and isfinite(p) and p > slip for p in prices):
            raise ValueError("unpriced contract")
        frames[reference.format_symbol("NIFTY", expiry, k, side)] = pd.DataFrame(
            dict(open=prices, high=prices, low=prices, close=prices, volume=10000),
            index=times,
        )
    if not frames:
        raise ValueError("unpriced contract")
    return strategy_inputs(bars, frames, starts, expiries, cutoffs)


def strategy_inputs(bars, frames, starts, expiries, cutoffs=None, market="NIFTY"):
    requests = {}
    closes = {b.at + timedelta(minutes=1): i for i, b in enumerate(bars)}

    def adapter(template, lots):
        class Options(bt.Strategy):
            exchange = "NFO"
            interval = "1m"
            symbols = tuple(frames)

            def new_rule(self):
                return replace(template, latch=0)

            def init(self):
                self.rule = self.new_rule()
                self.held = None
                self.pending = None
                self.session = None

            def on_fill(self, fill):
                if self.pending and self.pending[1] == "enter":
                    self.held = self.pending[0]
                    self.rule.accepted(self.held)
                else:
                    self.held = None
                self.pending = None

            def on_bar(self, bar):
                i = closes[self.now]
                spot = bars[i]
                day = spot.at.date()
                if self.session != day:
                    self.held = self.pending = None
                    self.session = day
                    self.rule = self.new_rule()
                cutoff = (cutoffs or {}).get(template.name, (cutoffs or {}).get("*"))
                if cutoff and self.now.hour * 60 + self.now.minute >= cutoff:
                    if self.held:
                        symbol = reference.format_symbol(
                            market, expiries[day], self.held.strike, self.held.side
                        )
                        self.pending = (self.held, "manual")
                        self.exit(symbol=symbol, reason="manual")
                    return
                proposal = None
                if not isinstance(self.rule, Orb) or (i + 1 - starts[day]) % 5 == 0:
                    proposal = self.rule.decide(bars[starts[day] : i + 1])
                intent = self.held or proposal
                if not intent:
                    return
                reason = exit_reason(intent, spot) if self.held else "enter"
                if not reason:
                    return
                symbol = reference.format_symbol(
                    market, expiries[day], intent.strike, intent.side
                )
                if symbol not in frames:
                    raise ValueError("unpriced contract")
                self.pending = (intent, reason)
                requests[template.name, self.now] = (intent, reason)
                if self.held:
                    self.exit(symbol=symbol)
                else:
                    self.buy(lots=lots, symbol=symbol)

        Options.__name__ = template.name
        return Options

    return adapter, frames, requests, closes, starts, expiries
