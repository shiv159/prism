"""PRISM Spot decisions on an OpenAlgo multi-symbol option portfolio."""

from datetime import timedelta, time
from math import isfinite
from dataclasses import replace
import openalgo.backtest as bt
from openalgo.backtest import costs, reference
import pandas as pd
from .core import exit_reason


def replay(bars, quotes, strategies, *, capital=20000, lots=1, slip=0.05):
    if not bars or bars[0].at.time() != time(9, 15):
        raise ValueError("missing session open")
    if any(b.at != bars[0].at + timedelta(minutes=i) for i, b in enumerate(bars)):
        raise ValueError("session gap")
    if len(bars) != 375:
        raise ValueError("incomplete session")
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
    day = bars[0].at.date()
    times = [b.at for b in bars]
    frames = {}
    for expiry, k, side in sorted({key[1:] for key in quotes}):
        prices = [quotes.get((at, expiry, k, side)) for at in times]
        if not all(p is not None and isfinite(p) and p > slip for p in prices):
            raise ValueError("unpriced contract")
        frames[reference.format_symbol("NIFTY", expiry, k, side)] = pd.DataFrame(
            dict(open=prices, high=prices, low=prices, close=prices, volume=10000),
            index=times,
        )
    if not frames:
        raise ValueError("unpriced contract")
    signals = []
    events = []
    closes = {b.at + timedelta(minutes=1): i for i, b in enumerate(bars)}

    def adapter(template):
        class Options(bt.Strategy):
            exchange = "NFO"
            interval = "1m"
            symbols = tuple(frames)

            def init(self):
                self.rule = replace(template, latch=0)
                self.held = None
                self.pending = None

            def on_fill(self, fill):
                intent, reason, spot = self.pending
                if reason == "enter":
                    self.held = intent
                    self.rule.accepted(intent)
                else:
                    self.held = None
                events.append((template.name, fill["time"], reason))
                signals.append(
                    dict(
                        strategy=template.name,
                        at=fill["time"].isoformat(),
                        symbol=fill["symbol"],
                        spot_close=spot,
                        contract=[
                            "NIFTY",
                            str(day),
                            intent.side,
                            intent.strike,
                            int(fill["quantity_units"]),
                        ],
                        action="enter" if reason == "enter" else "exit",
                        reason=reason,
                        stop=intent.stop,
                        target=intent.target,
                    )
                )
                self.pending = None

            def on_bar(self, bar):
                i = closes[self.now]
                spot = bars[i]
                proposal = self.rule.decide(bars[: i + 1])
                intent = self.held or proposal
                if not intent:
                    return
                reason = exit_reason(intent, spot) if self.held else "enter"
                if not reason:
                    return
                symbol = reference.format_symbol(
                    "NIFTY", day, intent.strike, intent.side
                )
                if symbol not in frames:
                    raise ValueError("unpriced contract")
                self.pending = (intent, reason, spot.close)
                if self.held:
                    self.exit(symbol=symbol)
                else:
                    self.buy(lots=lots, symbol=symbol)

        Options.__name__ = template.name
        return Options

    result = bt.backtest(
        [adapter(s) for s in strategies],
        data=frames,
        capital=capital,
        account_capital=capital,
        slippage=bt.ticks(round(slip * 20)) if slip else 0,
        costs=costs.CostModel(brokerage=costs.flat(20)),
    )
    for row in result.orders.dropna(subset=["reject_code"]).itertuples():
        events.append((row.strategy, row.time, "rejected"))
    exits = {
        (d["strategy"], pd.Timestamp(d["at"])): d
        for d in signals
        if d["action"] == "exit"
    }
    trades = []
    for t in result.trades.itertuples():
        d = exits[t.strategy, t.exit_time]
        trades.append(
            dict(
                strategy=t.strategy,
                entry=t.entry_time,
                exit=t.exit_time,
                side=d["contract"][2],
                strike=d["contract"][3],
                qty=t.entry_units,
                buy=t.entry_price_rupees,
                sell=t.exit_price_rupees,
                reason=d["reason"],
                gross=t.gross_pnl_rupees,
            )
        )
    equity = [
        dict(at=ts, cash=row.free_cash_rupees, equity=row.equity_rupees)
        for ts, row in result.account.iterrows()
    ]
    return dict(
        decisions=signals,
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
