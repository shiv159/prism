"""Rebuild raw decisions from first accepted bars, ignoring recorded signals."""

from dataclasses import asdict
from datetime import time
from math import isfinite
from pathlib import Path

import pandas as pd

from prism.core.context import build_session_context
from prism.core.decisions import ts_to_ist_date, ts_to_ist_time
from prism.core.registry import StrategyDefinition, resolve_rule
from prism.hosted.evidence import read_events


def replay_events(path: Path, defn: StrategyDefinition) -> list[dict]:
    return replay(read_events(path), defn)


def replay(events, defn):
    rule = resolve_rule(defn)
    bars, decisions = [], []
    last_day = None
    last_available = 0
    active = False
    for event in events:
        if event["type"] == "halt":
            raise ValueError("halted tape")
        if event["type"] != "bar":
            continue
        bar = {k: event[k] for k in ("ts", "open", "high", "low", "close", "volume")}
        ts = bar["ts"]
        available = event["available_ts"]
        if (
            type(ts) is not int
            or ts % 60
            or not isfinite(available)
            or available < max(ts + 60, last_available)
        ):
            raise ValueError("invalid bar clock")
        day = ts_to_ist_date(ts)
        if day != last_day:
            if ts_to_ist_time(ts) != time(9, 15) or (last_day and day < last_day):
                raise ValueError("missing session open or unordered session")
            active = False
        elif ts != bars[-1]["ts"] + 60 or ts_to_ist_time(ts) >= time(15, 30):
            raise ValueError("duplicate, missing or out-of-session bar")
        o, h, low, c, v = (bar[k] for k in ("open", "high", "low", "close", "volume"))
        if not all(
            type(x) in (int, float) and isfinite(x) for x in (o, h, low, c, v)
        ) or not (0 < low <= min(o, c) <= max(o, c) <= h and v >= 0):
            raise ValueError("invalid OHLCV")
        bars.append(bar)
        last_day, last_available = day, available
        if event["warmup"] is True and not active:
            continue
        if event["warmup"] is not False:
            raise ValueError("invalid warmup")
        active = True
        context = build_session_context(
            pd.DataFrame(bars),
            day,
            as_of_ts=ts + 60,
            prior_trading_sessions=rule.requirements.prior_trading_sessions,
            strike_step=defn.strike_step,
        )
        result = rule.evaluate_context(context)
        if result.reason == "history_incomplete":
            raise ValueError("incomplete history")
        signal = next((asdict(s) for s in result.signals if s.ts == ts), None)
        decisions.append(dict(ts=ts, as_of_ts=available, signal=signal))
    if not decisions:
        raise ValueError("no evaluated minutes")
    return decisions
