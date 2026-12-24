"""Read-only OpenAlgo Python Strategies entry point for daily NIFTY rules."""

from dataclasses import asdict
from datetime import datetime, time
import json
import os
from time import sleep, time as now

import pandas as pd

from prism.core.bars import normalize_history
from prism.core.context import build_session_context
from prism.core.decisions import IST
from prism.core.registry import resolve_rule


# Dhan can publish a provisional close immediately after a minute boundary.
PUBLICATION_DELAY = 2.0


def evaluate_close(frame, rule, opening, close):
    """Use broker minute opens, never the adapter's local receipt timestamp."""
    bars = [
        bar for bar in normalize_history(frame, now_ts=close) if bar["ts"] >= opening
    ]
    if [b["ts"] for b in bars] != list(range(opening, close, 60)):
        raise ValueError("Incomplete NIFTY history from session open")
    context = build_session_context(
        pd.DataFrame(bars),
        datetime.fromtimestamp(opening, IST).date().isoformat(),
        as_of_ts=close,
        strike_step=rule.definition.strike_step,
    )
    result = rule.evaluate_context(context)
    signal = next((asdict(s) for s in result.signals if s.ts == close - 60), None)
    return dict(strategy=rule.id, bar=bars[-1], signal=signal, reason=result.reason)


def record_session(client, definition):
    rule = resolve_rule(definition)
    start = now()
    day = datetime.fromtimestamp(start, IST).date()
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = int(datetime.combine(day, time(15, 30), IST).timestamp())
    close = max(opening, int(start // 60) * 60) + 60
    while close <= end:
        sleep(max(0, close + PUBLICATION_DELAY - now()))
        if client.analyzerstatus()["data"]["analyze_mode"] is not True:
            raise RuntimeError("Analyzer mode required")
        frame = client.history(
            symbol=definition.underlying,
            exchange="NSE_INDEX",
            interval="1m",
            start_date=day.isoformat(),
            end_date=day.isoformat(),
            source="api",
        )
        if not isinstance(frame, pd.DataFrame):
            raise RuntimeError("Broker history unavailable")
        decision = evaluate_close(frame, rule, opening, close)
        ready = now()
        if ready - close > 5:
            raise RuntimeError("Stale candle")
        print(
            json.dumps(dict(decision, available_ts=ready), allow_nan=False), flush=True
        )
        close += 60


def run(definition):
    from openalgo import api

    client = api(
        api_key=os.environ["OPENALGO_API_KEY"],
        host=os.environ["OPENALGO_HOST"],
        timeout=5,
    )
    try:
        record_session(client, definition)
    finally:
        client.client.close()
