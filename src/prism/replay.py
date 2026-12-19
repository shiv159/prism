"""Single-session mock option execution. No broker client."""

from datetime import time, timedelta
from math import isfinite
from openalgo.backtest import costs, reference
from .core import exit_reason


def replay(bars, quotes, strategies, *, capital=20000, lots=1, slip=0.05):
    if not bars or bars[0].at.time() != time(9, 15):
        raise ValueError("missing session open")
    if (
        not isfinite(capital)
        or capital <= 0
        or type(lots) is not int
        or lots <= 0
        or not isfinite(slip)
        or slip < 0
    ):
        raise ValueError("invalid sizing")
    names = [s.name for s in strategies]
    if not names or len(set(names)) != len(names):
        raise ValueError("expected distinct strategies")
    cash = capital
    trades, events, equity = [], [], []
    decisions = []
    held = {}
    pending = []
    day = bars[0].at.date()

    qty = lots * reference.default_tables().lot_size("NIFTY", "NFO", day, day)

    def price(at, signal):
        value = quotes.get((at, day, signal.strike, signal.side))
        if value is None or not isfinite(value) or value <= slip:
            raise ValueError("unpriced contract")
        return value

    for i, bar in enumerate(bars):
        if bar.at != bars[0].at + timedelta(minutes=i) or bar.at.time() >= time(15, 30):
            raise ValueError("unexpected session gap or boundary")
        # Execute prior decisions at the next open. Release capital first.
        for reason, strategy, signal in pending:
            name = strategy.name
            opening = price(bar.at, signal)
            if reason == "enter":
                entry = opening + slip
                if cash < entry * qty:
                    events.append((name, bar.at, "rejected"))
                    continue
                cash -= entry * qty
                held[name] = (signal, bar.at, entry)
                strategy.accepted(signal)
            else:
                _, start, entry = held.pop(name)
                cash += (opening - slip) * qty
                trades.append(
                    dict(
                        strategy=name,
                        entry=start,
                        exit=bar.at,
                        side=signal.side,
                        strike=signal.strike,
                        qty=qty,
                        buy=entry,
                        sell=opening - slip,
                        reason=reason,
                        gross=(opening - slip - entry) * qty,
                    )
                )
            symbol = reference.format_symbol("NIFTY", day, signal.strike, signal.side)
            decisions.append(
                dict(
                    symbol=symbol,
                    strategy=name,
                    at=bar.at.isoformat(),
                    spot_close=bars[i - 1].close,
                    contract=["NIFTY", str(day), signal.side, signal.strike, qty],
                    action="enter" if reason == "enter" else "exit",
                    reason=reason,
                    stop=signal.stop,
                    target=signal.target,
                )
            )
            events.append((name, bar.at, reason))
        equity.append(
            dict(
                at=bar.at,
                cash=cash,
                equity=cash + sum(price(bar.at, h[0]) * qty for h in held.values()),
            )
        )
        exits, entries = [], []
        for strategy in strategies:
            proposed = strategy.decide(bars[: i + 1])
            if strategy.name in held:
                current = held[strategy.name][0]
                reason = exit_reason(current, bar)
                if reason:
                    exits.append((reason, strategy, current))
            elif proposed:
                entries.append(("enter", strategy, proposed))
        pending = exits + entries
    if held or pending:
        raise ValueError("incomplete session, exposure or pending action remains")
    fees = 0.0
    if trades:
        fills = [v for t in trades for v in (t["buy"], t["sell"])]
        table = costs.trade_costs(
            ["BUY", "SELL"] * len(trades),
            fills,
            [qty] * len(fills),
            str(day),
            "NFO_OPT",
            brokerage=costs.flat(20),
        )
        fees = float(costs.contract_note(table).total.sum())
    equity[-1]["cash"] -= fees
    equity[-1]["equity"] -= fees
    return dict(
        decisions=decisions,
        trades=trades,
        equity=equity,
        events=events,
        summary=dict(
            mode="MOCK",
            gate="HOLD",
            starting_capital=capital,
            ending_capital=round(cash - fees, 2),
            fees=fees,
            trades=len(trades),
            order_requests=0,
        ),
    )
