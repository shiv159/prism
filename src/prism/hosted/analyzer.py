"""Analyzer-only OpenAlgo Python Strategies entry point for daily NIFTY rules."""

from dataclasses import asdict
from datetime import datetime, time
import json
import os
import re
from contextlib import nullcontext
from time import perf_counter, sleep, time as now
from urllib.parse import urlsplit

import pandas as pd

from prism.run_monitor import monitor
from prism.rms import (
    StaleSignal,
    _analyzer as _require_analyzer_mode,
    _reconcile,
    _start,
    from_definition,
    ownership,
    find_pair,
)
from prism.core.bars import normalize_history
from prism.core.context import build_session_context
from prism.core.decisions import IST
from prism.core.registry import resolve_rule


# Dhan can publish a provisional close immediately after a minute boundary.
PUBLICATION_DELAY = 2.0
_HOST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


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


def _validate_environment():
    host = os.environ["OPENALGO_HOST"]
    api_key = os.environ["OPENALGO_API_KEY"]
    strategy_id = os.environ["STRATEGY_ID"]
    parsed_host = urlsplit(host)
    if (
        not _HOST_ID_RE.fullmatch(strategy_id)
        or parsed_host.scheme not in ("http", "https")
        or parsed_host.hostname not in ("localhost", "127.0.0.1", "::1")
        or not parsed_host.port
        or parsed_host.username is not None
        or parsed_host.path not in ("", "/")
        or parsed_host.query
        or parsed_host.fragment
        or not api_key.strip()
    ):
        raise ValueError("Invalid Analyzer environment")


def _owner(rule):
    return "yaml:" + rule.id + ":" + os.environ["STRATEGY_ID"]


def start_rms(client, rule, signal, close, rms_ids):
    day = datetime.fromtimestamp(close, IST).date()
    with ownership(rms_ids, day, _owner(rule)) as db:
        return _dispatch(client, rule, signal, close, rms_ids, db)


def _previous(db, key):
    db.execute("""CREATE TABLE IF NOT EXISTS yaml_starts (
        day TEXT, ce INTEGER, candle INTEGER, run_id INTEGER,
        PRIMARY KEY(day, ce))""")
    row = db.execute(
        "SELECT candle, run_id FROM yaml_starts WHERE day=? AND ce=?", key
    ).fetchone()
    if row:
        candle, last_run = row
        if last_run is None:
            raise RuntimeError(
                "Unconfirmed RMS start. Inspect OpenAlgo before restarting"
            )
        return candle, last_run
    return None, None


def _dispatch(client, rule, signal, close, rms_ids, db, timing=None, *, rms_names=None):
    """The session holds exclusive ownership while reconciling and starting."""
    if signal["ts"] != close - 60 or signal["side"] not in ("CE", "PE"):
        raise ValueError("Invalid RMS signal")
    day = datetime.fromtimestamp(close, IST)
    if day.time() >= time.fromisoformat(rule.entry_until):
        return "cutoff"
    ids = dict(zip(("CE", "PE"), rms_ids, strict=True))
    key = (day.date().isoformat(), ids["CE"])
    candle, last_run = _previous(db, key)
    if candle is not None:
        if close <= candle:
            return "duplicate"
    began = perf_counter()
    reason = _reconcile(
        client, rms_ids, from_definition(rule), day.date(), last_run, clock=now, rms_names=rms_names
    )
    reconciled = perf_counter()
    if timing is not None:
        timing["reconcile"] = (reconciled - began) * 1000
    if reason:
        return reason
    with db:
        db.execute(
            "INSERT OR REPLACE INTO yaml_starts VALUES (?, ?, ?, NULL)",
            (*key, close),
        )

    def cancel():
        with db:
            if last_run is None:
                db.execute("DELETE FROM yaml_starts WHERE day=? AND ce=?", key)
            else:
                db.execute(
                    "UPDATE yaml_starts SET candle=?, run_id=? WHERE day=? AND ce=?",
                    (candle, last_run, *key),
                )

    committed = perf_counter()
    if timing is not None:
        timing["checkpoint"] = (committed - reconciled) * 1000
    result = _start(
        client,
        ids[signal["side"]],
        close,
        clock=now,
        details=True,
        before_dispatch=cancel,
        journal=(db, rms_ids),
    )
    with db:
        db.execute(
            "UPDATE yaml_starts SET run_id=? WHERE day=? AND ce=?",
            (result["run_id"], *key),
        )
    if timing is not None:
        timing["dispatch"] = (perf_counter() - committed) * 1000
    return result


def record_session(client, definition, *, sandbox_session=None, rms_ids=None, sandbox_recurring=False, rms_names=None):
    if sandbox_recurring and (sandbox_session is not None or (rms_ids is None and rms_names is None)):
        raise ValueError("Recurring sandbox requires a pair and no session date")
    rule = resolve_rule(definition)
    start = now()
    day = datetime.fromtimestamp(start, IST).date()
    if sandbox_session is not None and day.isoformat() != sandbox_session:
        print("Outside authorized Analyzer session", flush=True)
        return
    if rms_names is not None:
        if rms_ids is not None:
            raise ValueError("Choose one RMS binding")
        _require_analyzer_mode(client)
        rms_ids = find_pair(client, rms_names)
    if rms_ids is not None and not (sandbox_session or sandbox_recurring):
        raise ValueError("Sandbox requires bound date")
    if rms_ids is not None:
        _reconcile(client, rms_ids, from_definition(definition), day, None, clock=now, rms_names=rms_names)
    claim = (
        ownership(rms_ids, day, _owner(definition), rms_names=rms_names)
        if rms_ids is not None
        else nullcontext()
    )
    with claim as db:
        if db is not None:
            _, last_run = _previous(db, (day.isoformat(), rms_ids[0]))
            if last_run is not None:
                _reconcile(
                    client,
                    rms_ids,
                    from_definition(definition),
                    day,
                    last_run,
                    clock=now,
                    resume=monitor,
                    rms_names=rms_names,
                )
        _record(client, definition, rule, start, day, rms_ids, db, rms_names=rms_names)


def _record(client, definition, rule, start, day, rms_ids, db, *, rms_names=None):
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = int(datetime.combine(day, time(15, 30), IST).timestamp())
    close = max(opening, int(start // 60) * 60) + 60
    while close <= end:
        sleep(max(0, close + PUBLICATION_DELAY - now()))
        began = perf_counter()
        _require_analyzer_mode(client)
        checked = perf_counter()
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
        fetched = perf_counter()
        decision = evaluate_close(frame, rule, opening, close)
        ready = now()
        timing = dict(
            analyzer=(checked - began) * 1000,
            history=(fetched - checked) * 1000,
            evaluate=(perf_counter() - fetched) * 1000,
            reconcile=0,
            checkpoint=0,
            dispatch=0,
        )
        if not 0 <= ready - close <= 5:
            decision["execution"] = "stale"
        elif rms_ids and decision["signal"]:
            try:
                decision["execution"] = _dispatch(
                    client,
                    definition,
                    decision["signal"],
                    close,
                    rms_ids,
                    db=db,
                    timing=timing,
                    rms_names=rms_names,
                )
            except StaleSignal:
                decision["execution"] = "stale"
        print(
            json.dumps(
                dict(decision, available_ts=ready, timing_ms=timing),
                allow_nan=False,
                default=str,
            ),
            flush=True,
        )
        if isinstance(decision.get("execution"), dict):
            sid = rms_ids[("CE", "PE").index(decision["signal"]["side"])]
            monitor(client, sid, decision["execution"]["run_id"])
        close += 60


def run(definition, *, sandbox_session=None, rms_ids=None, sandbox_recurring=False, rms_names=None):
    if (
        sandbox_session
        and datetime.fromtimestamp(now(), IST).date().isoformat() != sandbox_session
    ):
        print("Outside authorized Analyzer session", flush=True)
        return
    _validate_environment()
    from openalgo import api

    client = api(
        api_key=os.environ["OPENALGO_API_KEY"],
        host=os.environ["OPENALGO_HOST"],
        timeout=5,
    )
    try:
        _require_analyzer_mode(client)
        record_session(
            client, definition, sandbox_session=sandbox_session, rms_ids=rms_ids,
            sandbox_recurring=sandbox_recurring, rms_names=rms_names
        )
    finally:
        client.client.close()
