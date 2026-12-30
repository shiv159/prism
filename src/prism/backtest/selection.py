"""Select a strike using only completed option bars."""
from datetime import datetime, time
from math import erf, isfinite, log, sqrt

from prism.core.decisions import IST


def _finite_number(value, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a real number")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Missing or invalid {label}") from exc
    if not isfinite(num):
        raise ValueError(f"Non-finite {label}")
    return num


def model_delta(spot, strike, iv, years, rate, side):
    """Black-Scholes spot delta. IV is in percentage points. Yield is zero."""
    if side not in ("CE", "PE"):
        raise ValueError("Option side must be CE or PE")
    spot, strike, iv, years, rate = (
        _finite_number(spot, "spot"),
        _finite_number(strike, "strike"),
        _finite_number(iv, "iv"),
        _finite_number(years, "years"),
        _finite_number(rate, "rate"),
    )
    if min(spot, strike, iv, years) <= 0:
        raise ValueError("Invalid model inputs for calculated delta")
    sigma = iv / 100
    denom = sigma * sqrt(years)
    if denom <= 0 or not isfinite(denom):
        raise ValueError("Invalid volatility-time scale for calculated delta")
    d1 = (log(spot / strike) + (rate + sigma * sigma / 2) * years) / denom
    call = (1 + erf(d1 / sqrt(2))) / 2
    return call if side == "CE" else call - 1


def validate_selector_target(kind, target):
    target = _finite_number(target, "selector target")
    if target <= 0:
        raise ValueError("Selector target must be finite and positive")
    if kind in ("calculated_delta", "recorded_delta") and target > 1:
        raise ValueError("Delta target magnitude must be greater than 0 and at most 1")


def research_strike(selector, chain, ts, spot, atm, step, side, expiry):
    if side not in ("CE", "PE"):
        raise ValueError("Option side must be CE or PE")
    kind, band, target = (selector[k] for k in ("kind", "band", "target"))
    validate_selector_target(kind, target)
    target = float(target)
    if type(band) is not int or not 0 <= band <= 10:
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
            value = _finite_number(bar.close, "option close")
            if value <= 0:
                raise ValueError("Option close must be positive for premium selector")
        elif kind == "calculated_delta":
            value = model_delta(spot, strike, bar.iv, years, selector["rate"], side)
        elif kind == "recorded_delta":
            try:
                delta = _finite_number(bar.delta, "recorded delta")
                delta_ts = _finite_number(bar.delta_ts, "recorded delta_ts")
            except ValueError as exc:
                raise ValueError("Missing, stale or invalid recorded delta") from exc
            if (not ts <= delta_ts <= ts + 60
                    or not (-1 <= delta < 0 if side == "PE" else 0 < delta <= 1)):
                raise ValueError("Missing, stale or invalid recorded delta")
            value = delta
        else:
            raise ValueError("Unknown research selector")
        candidates.append((abs(abs(value) - target), abs(offset), strike))
    return min(candidates)[2], side
