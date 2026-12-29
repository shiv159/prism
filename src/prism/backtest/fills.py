"""Adverse, exchange-tick-aligned prices for option replay."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite


def option_fill_price(price, tick_size, slippage_ticks, *, buy):
    if isinstance(price, bool) or isinstance(tick_size, bool):
        raise ValueError("price and tick_size must be real numbers")
    px = float(price)
    tk = float(tick_size)
    if not isfinite(px) or px <= 0:
        raise ValueError(f"price must be finite and positive, got {price!r}")
    if not isfinite(tk) or tk <= 0:
        raise ValueError(f"tick_size must be finite and positive, got {tick_size!r}")
    if type(slippage_ticks) is not int or slippage_ticks < 0:
        raise ValueError(f"slippage_ticks must be a non-negative int, got {slippage_ticks!r}")
    tick = Decimal(str(tick_size))
    # Discard numerical noise from floating-point stop and target calculations.
    units = (Decimal(str(price)) / tick).quantize(Decimal("0.000000001"))
    if buy:
        units = units.to_integral_value(rounding=ROUND_CEILING) + slippage_ticks
    else:
        units = max(1, units.to_integral_value(rounding=ROUND_FLOOR) - slippage_ticks)
    return float(units * tick)
