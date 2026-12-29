"""Explicit session cutoffs for isolated research replays."""
import json
import os
from datetime import datetime, time

from prism.core.decisions import IST, validate_cutoffs


def special_policy():
    return json.loads(os.getenv("PRISM_RESEARCH_SPECIAL_SESSIONS", "{}"))


def session_overrides(day):
    return special_policy().get(str(day), {})


def special_grid(calendar, day, policy):
    spot, option = (calendar.session(exchange, day) for exchange in ("NSE", "NFO"))
    if not spot or not option:
        raise ValueError(f"No overlapping market session on {day}")
    for exchange in ("NSE", "NFO"):
        if calendar.coverage(exchange, day) != "sourced":
            raise ValueError(f"Unverified {exchange} calendar on {day}")
    start = max(spot[0], option[0]) // 10**9
    end = min(spot[1], option[1]) // 10**9
    grid = range(start, end, 60)
    validate_cutoffs(**policy, session_grid=grid)
    return grid


def regular_grid(day, nse, nfo):
    """Return the standard grid when both exchanges cover it in full."""
    start = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = start + 375 * 60
    if all(hours and hours[0] <= start * 10**9 and hours[1] >= end * 10**9
           for hours in (nse, nfo)):
        return range(start, end, 60)
