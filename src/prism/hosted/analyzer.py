"""Analyzer-only OpenAlgo Python Strategies entry point for daily NIFTY rules."""

from dataclasses import asdict
from datetime import datetime, time
import json
import os
import re
from math import isfinite
from time import sleep, time as now
from urllib.parse import urlsplit

import pandas as pd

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


def _require_analyzer_mode(client):
    status = client.analyzerstatus()
    if (
        not isinstance(status, dict)
        or status.get("status") != "success"
        or not isinstance(status.get("data"), dict)
        or status["data"].get("analyze_mode") is not True
        or status["data"].get("mode") != "analyze"
    ):
        raise RuntimeError("Analyzer mode required")


def start_rms(client, rule, signal, close, rms_ids):
    """One dedicated pair and one scheduled producer. Never retry a start."""
    if signal["ts"] != close - 60 or signal["side"] not in ("CE", "PE"):
        raise ValueError("Invalid RMS signal")
    day = datetime.fromtimestamp(close, IST)
    if day.time() >= time.fromisoformat(rule.entry_until):
        return "cutoff"
    ids = dict(zip(("CE", "PE"), rms_ids, strict=True))
    if min(ids.values()) <= 0 or len(set(ids.values())) != 2:
        raise ValueError("Expected two distinct RMS strategies")
    starts = 0
    loss = 0.0
    for side, sid in ids.items():
        reply = client.strategystatus(strategy_id=sid)
        data = reply["data"]
        expected = dict(id=sid, underlying=rule.underlying, underlying_exchange="NSE_INDEX",
                        product=rule.product, pricetype="MARKET", strategy_kind="batch",
                        strategy_type="intraday", exit_time=rule.exit_at, scheduler=None,
                        overall_sl_mtm=float(rule.overall_sl_mtm), overall_target_mtm=None,
                        trail_sl_to_entry=False, lock_profit=None)
        if (reply["status"] != "success" or data["live_enabled"] is not False
                or data["entry_time"] not in (None, "09:15")
                or any(data[k] != v for k, v in expected.items())):
            raise RuntimeError("RMS configuration mismatch")
        leg, = data["legs"]
        spec = dict(option_type=side, segment="options", position="B", lots=rule.lots,
                    expiry="weekly", strike_mode="atm", atm_offset="ATM",
                    risk_unit="percent", sl_pts=float(rule.option_sl_pct * 100),
                    target_pts=float(rule.option_target_pct * 100))
        if {k: v for k, v in leg.items() if k != "id"} != spec:
            raise RuntimeError("RMS leg mismatch")
        if data["status"] != "stopped" or data["current_run_id"] is not None or reply["run"] is not None:
            return "busy"
        history = client.strategyruns(strategy_id=sid, limit=100)
        if history["status"] != "success" or len(history["data"]) >= 100:
            raise RuntimeError("Incomplete RMS history")
        for run in history["data"]:
            started = datetime.fromisoformat(run["started_at"])
            if (started.tzinfo is None or run["strategy_id"] != sid or not run["stopped_at"]
                    or started.timestamp() > now()):
                raise RuntimeError("Unresolved RMS run")
            if started.astimezone(IST).date() == day.date():
                if run["mode"] != "sandbox" or not isfinite(run["pnl_realized"]):
                    raise RuntimeError("Unexpected RMS mode")
                starts += 1
                loss += max(0, -run["pnl_realized"]) + float(rule.fee_reserve + rule.slippage_reserve)
    reserve = float(rule.overall_sl_mtm + rule.fee_reserve + rule.slippage_reserve)
    if starts >= rule.max_trades_per_day or loss + reserve > rule.max_daily_loss:
        return "daily_limit"
    _require_analyzer_mode(client)
    if not 0 <= now() - close <= 5:
        raise RuntimeError("Stale RMS signal")
    result = client.strategystart(strategy_id=ids[signal["side"]], mode="sandbox")
    if (result.get("status") != "success" or result.get("mode") != "sandbox"
            or not result.get("run_id") or len(result.get("legs", [])) != 1
            or result["legs"][0].get("ok") is not True
            or result["legs"][0].get("acknowledged") is not True):
        raise RuntimeError("Unconfirmed RMS start. Inspect OpenAlgo before restarting")
    return dict(run_id=result["run_id"], symbol=result["legs"][0]["symbol"])


def record_session(client, definition, *, sandbox_session=None, rms_ids=None):
    rule = resolve_rule(definition)
    start = now()
    day = datetime.fromtimestamp(start, IST).date()
    if sandbox_session is not None and day.isoformat() != sandbox_session:
        print("Outside authorized Analyzer session", flush=True)
        return
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = int(datetime.combine(day, time(15, 30), IST).timestamp())
    close = max(opening, int(start // 60) * 60) + 60
    while close <= end:
        sleep(max(0, close + PUBLICATION_DELAY - now()))
        _require_analyzer_mode(client)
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
        if not 0 <= ready - close <= 5:
            raise RuntimeError("Stale candle")
        if sandbox_session and rms_ids and decision["signal"]:
            decision["execution"] = start_rms(client, definition, decision["signal"], close, rms_ids)
        print(
            json.dumps(
                dict(decision, available_ts=ready),
                allow_nan=False,
                default=str,
            ),
            flush=True,
        )
        close += 60


def run(definition, *, sandbox_session=None, rms_ids=None):
    if sandbox_session and datetime.fromtimestamp(now(), IST).date().isoformat() != sandbox_session:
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
        record_session(client, definition, sandbox_session=sandbox_session, rms_ids=rms_ids)
    finally:
        client.client.close()
