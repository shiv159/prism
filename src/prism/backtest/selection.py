"""Select a strike using only completed option bars."""
from datetime import datetime, time
from math import erf, isfinite, log, sqrt

from prism.core.decisions import IST


def model_delta(spot, strike, iv, years, rate, side):
    """Black-Scholes spot delta. IV is in percentage points. Yield is zero."""
    if not all(isfinite(x) for x in (spot, strike, iv, years, rate)) or min(spot, strike, iv, years) <= 0:
        raise ValueError("Invalid model inputs for calculated delta")
    sigma = iv / 100
    d1 = (log(spot / strike) + (rate + sigma * sigma / 2) * years) / (sigma * sqrt(years))
    call = (1 + erf(d1 / sqrt(2))) / 2
    return call if side == "CE" else call - 1


def validate_selector_target(kind, target):
    if not isfinite(target) or target <= 0:
        raise ValueError("Selector target must be finite and positive")
    if kind in ("calculated_delta", "recorded_delta") and target > 1:
        raise ValueError("Delta target magnitude must be greater than 0 and at most 1")


def research_strike(selector, chain, ts, spot, atm, step, side, expiry):
    kind, band, target = (selector[k] for k in ("kind", "band", "target"))
    validate_selector_target(kind, target)
    if not 0 <= band <= 10:
        raise ValueError("Invalid selector band")
    finish = datetime.combine(datetime.fromisoformat(expiry).date(), time(15, 30), tzinfo=IST)
    years = (finish.timestamp() - (ts + 60)) / (365 * 86400)
    candidates = []
    for offset in range(-band, band + 1):
        strike = atm + offset * step
        bar = chain.get((strike, side))
        if bar is None:
            raise ValueError(f"Missing selector input for {expiry} {strike} {side} at {ts}")
        if kind == "premium":
            value = float(bar.close)
        elif kind == "calculated_delta":
            value = model_delta(spot, strike, float(bar.iv), years, selector["rate"], side)
        elif kind == "recorded_delta":
            if (not isfinite(bar.delta) or not isfinite(bar.delta_ts)
                    or not ts <= bar.delta_ts <= ts + 60
                    or not (-1 <= bar.delta < 0 if side == "PE" else 0 < bar.delta <= 1)):
                raise ValueError("Missing, stale or invalid recorded delta")
            value = bar.delta
        else:
            raise ValueError("Unknown research selector")
        candidates.append((abs(abs(value) - target), abs(offset), strike))
    return min(candidates)[2], side
