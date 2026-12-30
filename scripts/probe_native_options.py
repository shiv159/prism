"""Offline SDK 2.4.1 experiment. No credentials, broker client or production routing.

Spot and clock frames have timezone-aware minute-open indexes. The clock is a
non-traded NFO fixture. Expiry assignments are supplied by the caller, never
inferred from the next available option price.
"""
from dataclasses import dataclass
from datetime import date

import openalgo.backtest as bt
import pandas as pd
from openalgo.backtest import calendar, reference
from openalgo.backtest.data.quality import check_bars

from pathlib import Path

from prism.core.decisions import SpotSignal
from prism.core.strike import resolve_option_strike
from prism.plugin_runtime import Runtime


MINUTE = pd.Timedelta(minutes=1)
OHLCV = ["open", "high", "low", "close", "volume"]
IST = "Asia/Kolkata"


class IncompleteReplay(RuntimeError):
    """An unpriced exit must not become a stale SDK end-of-day fill."""


def _indexed(frame, exchange="NFO"):
    idx = frame.index
    if not isinstance(idx, pd.DatetimeIndex) or idx.tz is None:
        raise ValueError("expected timezone-aware minute opens")
    if not idx.is_unique or not idx.is_monotonic_increasing or not idx.equals(idx.floor("min")):
        raise ValueError("expected unique ordered minute opens")
    frame = frame.tz_convert(IST)
    report = check_bars(frame.assign(ts_open=idx.as_unit("ns").asi8),
                        exchange=exchange, interval="1m")
    for issue in report.issues:
        if issue.severity == "error":
            raise ValueError(f"{issue.check}: {issue.message}")
    return frame


def closed_spot(spot, now):
    """Read the closed prefix of a validated, open-labelled session."""
    return spot.iloc[:spot.index.searchsorted(now - MINUTE, side="right")]


@dataclass(frozen=True)
class Rule:
    name: str
    kind: str
    offset: int = 0


def entry_coverage(events, options):
    """Post-run availability, including misses and unlisted strikes before cash checks."""
    attempts = observed = 0
    for _, when, action, symbol in events:
        if action not in ("attempt", "unlisted"):
            continue
        attempts += 1
        frame = options.get(symbol)
        if frame is not None and when in frame.index:
            row = frame.loc[when]
            if row.fill_source == "REAL" and not row.estimated:
                observed += 1
    return observed, attempts


@dataclass(frozen=True)
class Session:
    entry_until: pd.Timestamp
    exit_at: pd.Timestamp
    cutoff: pd.Timestamp
    lotsize: int


def session_plan(day, expiry):
    times = calendar.default_calendar().intraday_times("NFO", day)
    if times is None or times.unverified or expiry < day:
        raise ValueError("invalid session or expiry")
    start, end, entry, cutoff = (
        pd.Timestamp(t, unit="ns", tz=IST)
        for t in (times.session_open, times.session_close, times.entry_until, times.square_off)
    )
    # Preserve Prism's afternoon limits on regular days. Do not silently
    # reinterpret the core strategies' fixed IST cutoffs for evening sessions.
    if start.hour != 9 or cutoff > start.normalize() + pd.Timedelta("15:10:00"):
        raise ValueError("unsupported special session")
    lot = reference.default_tables().lot_size("NIFTY", "NFO", day, expiry)
    return pd.date_range(start, end, freq="min", inclusive="left"), Session(
        entry, cutoff - 5 * MINUTE, cutoff, lot)


def signal_schedule(rule, sessions):
    """Feed completed prefixes to the shipping plugins. Spot exits are SDK probe fixtures."""
    filename = {"orb": "orb_nifty_1m.py", "ema": "ema_tunable.py"}[rule.kind]
    source = (Path(__file__).resolve().parents[1] / "strategies" / filename).read_text(encoding="utf-8")
    signals = {}
    for frame in sessions.values():
        runtime = Runtime(source, None)
        for i, ts in enumerate(frame.ts):
            prefix = frame.iloc[:i + 1]
            side = runtime.step(int(ts), prefix)
            if not side:
                continue
            direction = 1 if side == "CE" else -1
            close = float(prefix.close.iat[-1])
            if rule.kind == "orb":
                opening = prefix.iloc[:15]
                stop = opening.low.min() if direction == 1 else opening.high.max()
            else:
                stop = close * (1 - direction * 0.002)
            strike = resolve_option_strike(close, 50, side, rule.offset)
            signals[pd.Timestamp(ts, unit="s", tz=IST) + MINUTE] = SpotSignal(
                int(ts), direction, side, strike, close, stop, close + 2 * (close - stop), rule.kind
            )
    return signals


def _adapter(rule, sessions, symbols, expiries, events, plans):
    signals = signal_schedule(rule, sessions)

    class Adapter(bt.Strategy):
        exchange = "NFO"
        interval = "1m"
        product = "MIS"
        active = None
        exiting = False

        def on_bar(self, bar):
            now = pd.Timestamp(self.now).tz_convert(IST)
            day = now.date()
            plan = plans[day]
            if self.active:
                symbol, signal, submitted = self.active
                if self.positions[symbol].is_flat:
                    # This strategy permits one entry and no other working
                    # order while flat. Never cancel a pending protective exit.
                    if not self.exiting:
                        for order in self.orders:
                            self.cancel(order)
                            events.append((rule.name, now, "miss", symbol))
                    self.active = None
                    self.exiting = False
                elif submitted.date() != day or now > plan.cutoff:
                    raise IncompleteReplay(f"{rule.name} still holds {symbol} after {plan.cutoff}")
                elif self.exiting:
                    return
                else:
                    # A residual buy could reopen the position after exit.
                    # Only entry orders can be working before exiting is set.
                    for order in self.orders:
                        self.cancel(order)
                        events.append((rule.name, now, "cancel_remainder", symbol))
                    row = closed_spot(sessions[day], now).iloc[-1]
                    adverse = row.low if signal.direction == 1 else row.high
                    if signal.direction * (adverse - signal.stop_spot) <= 0:
                        reason = "stop"
                    elif signal.direction * (row.close - signal.target_spot) >= 0:
                        reason = "target"
                    elif now >= plan.exit_at:
                        reason = "scheduled"
                    else:
                        return
                    self.exit(symbol=symbol)
                    self.exiting = True
                    events.append((rule.name, now, reason, symbol))
                    return

            sig = signals.get(now)
            if sig is None or now >= plan.entry_until:
                return
            expiry = expiries[day]
            symbol = f"NIFTY{expiry:%d%b%y}{int(sig.strike)}{sig.side}".upper()
            if symbol not in symbols[1:]:
                events.append((rule.name, now, "unlisted", symbol))
                return
            self.buy(symbol=symbol, qty=plan.lotsize)
            self.active = (symbol, sig, now)
            events.append((rule.name, now, "attempt", symbol))

    Adapter.symbols = symbols
    Adapter.__name__ = rule.name
    return Adapter


def replay(spot, clock_symbol, clock, options, expiries: dict[date, date],
           rules=(Rule("Orb", "orb"), Rule("Ema", "ema")), capital=50_000, slippage=0):
    """Return native portfolio and decision trace for complete regular sessions."""
    spot, clock = _indexed(spot, "NSE"), _indexed(clock)
    if spot.empty or not spot.index.isin(clock.index).all() or clock_symbol in options:
        raise ValueError("require aligned spot and dedicated clock")
    if not rules or len({r.name for r in rules}) != len(rules):
        raise ValueError("expected distinct strategy names")
    sessions = {}
    plans = {}
    for day, ticks in clock.groupby(clock.index.date):
        if day not in expiries or expiries[day] < day:
            raise ValueError("missing or expired contract mapping")
        grid, plans[day] = session_plan(day, expiries[day])
        frame = spot.loc[spot.index.date == day]
        if not grid.equals(ticks.index) or not grid[grid < plans[day].cutoff].isin(frame.index).all():
            raise ValueError("incomplete session clock or spot")
        sessions[day] = frame.rename_axis(None).assign(ts=[int(t.timestamp()) for t in frame.index])
    data = {clock_symbol: clock[OHLCV]}
    for symbol, raw in options.items():
        frame = _indexed(raw)
        if not frame.index.isin(clock.index).all():
            raise ValueError("option outside clock")
        real = frame.loc[
            frame.fill_source.eq("REAL")
            & frame.estimated.eq(False)
            & frame.volume.gt(0),
            OHLCV,
        ]
        if not real.empty:
            data[symbol] = real
    if len(data) == 1:
        raise ValueError("no observed option prices")
    events = []
    classes = [_adapter(rule, sessions, tuple(data), expiries, events, plans) for rule in rules]
    result = bt.backtest(classes, data=data, capital=capital, account_capital=capital,
                         pool="shared", slippage=slippage)
    for rule in rules:
        positions = result.strategy(rule.name).final_positions
        if not positions.empty and positions.quantity_units.ne(0).any():
            raise IncompleteReplay(f"open position for {rule.name}")
    for order in result.orders.itertuples():
        if order.status == "Rejected":
            events.append((order.strategy, order.time, f"rejected:{order.reject_code}", order.symbol))
    events.sort(key=lambda event: event[1])
    if not result.orders.empty and result.orders.status.isin(["Submitted", "Partial"]).any():
        raise IncompleteReplay("working orders at end of replay")
    for trade in result.trades.itertuples():
        observed = data[trade.symbol].index
        if trade.entry_time not in observed or trade.exit_time not in observed:
            raise IncompleteReplay(f"unobserved fill on {trade.symbol}")
        if (trade.strategy, trade.entry_time, "attempt", trade.symbol) not in events:
            raise IncompleteReplay(f"late entry on {trade.symbol}")
    return result, events
