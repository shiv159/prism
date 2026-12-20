"""One session of closed, start-labelled minute bars in IST."""

from dataclasses import dataclass
from datetime import datetime, timedelta, time
from math import isfinite
from ..strategies import OPTIONS, spot_allows


@dataclass(frozen=True)
class Bar:
    at: datetime
    open: float
    high: float
    low: float
    close: float
    vix: float

    def __post_init__(self):
        if (
            self.at.utcoffset() != timedelta(hours=5, minutes=30)
            or self.at.second
            or self.at.microsecond
        ):
            raise ValueError("expected whole IST minute")
        if not all(
            isfinite(x) and x > 0
            for x in (self.open, self.high, self.low, self.close, self.vix)
        ):
            raise ValueError("invalid quote")
        if (
            not self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
        ):
            raise ValueError("invalid OHLC")


@dataclass(frozen=True)
class Signal:
    strategy: str
    at: datetime
    direction: int
    stop: float
    target: float
    strike: int
    side: str


def option_strike(close, step, direction, offset):
    from decimal import Decimal, ROUND_HALF_UP, ROUND_HALF_DOWN

    if direction not in (-1, 1) or step <= 0:
        raise ValueError("invalid contract")
    rounding = ROUND_HALF_UP if direction == 1 else ROUND_HALF_DOWN
    atm = (Decimal(str(close)) / step).to_integral_value(rounding=rounding)
    return (int(atm) + direction * offset) * step


@dataclass
class Orb:
    name: str
    step: int = 50
    offset: int = 0
    rr: float = 2
    latch: int = 0
    filters: dict | None = None

    def decide(self, bars):
        if len(bars) < 20 or len(bars) % 5:
            return None
        bar = bars[-1]
        at = bar.at + timedelta(minutes=1)
        high = max(b.high for b in bars[:15])
        low = min(b.low for b in bars[:15])
        if low <= bar.close <= high:
            self.latch = 0
            return None
        f = self.filters or OPTIONS
        direction = 1 if bar.close > high else -1
        if (
            self.latch == direction
            or not f["vix_min"] <= bar.vix <= f["vix_max"]
            or not f["start"] <= at.strftime("%H:%M") < f["end"]
            or not spot_allows(bars, direction, f)
            or direction * (bar.close - bars[-5].open) <= 0
        ):
            return None
        stop = low if direction == 1 else high
        return Signal(
            self.name,
            at,
            direction,
            stop,
            bar.close + self.rr * (bar.close - stop),
            option_strike(bar.close, self.step, direction, self.offset),
            "CE" if direction == 1 else "PE",
        )

    def accepted(self, signal):
        self.latch = signal.direction


def exit_reason(signal, bar):
    if bar.at.time() >= time(15, 4):
        return "scheduled"
    adverse = bar.low if signal.direction == 1 else bar.high
    if signal.direction * (adverse - signal.stop) <= 0:
        return "stop"
    if signal.direction * (bar.close - signal.target) >= 0:
        return "target"
    return None
