"""Run-scoped sandbox evidence and isolated one-shot diagnostic."""

from datetime import datetime, time, timedelta
import json
from pathlib import Path
from time import sleep, time as now

from prism import rms
from prism.plugin_host import _minutes
from prism.rms import IST, settings
from prism.run_monitor import verify_run
from prism.core.reference import calendar


def _preflight(client, ids, config, day):
    rms._analyzer(client)
    if reason := rms._reconcile(client, ids, config, day, None, diagnostic=True):
        raise RuntimeError(f"Diagnostic blocked by RMS: {reason}")


def smoke(client, ids, day, side, exit_at):
    stamp = now()
    close = int(stamp // 60 + 1) * 60
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = datetime.combine(day, time.fromisoformat(exit_at), IST)
    if (
        side not in ("CE", "PE")
        or day.weekday() >= 5
        or stamp < opening
        or not 120 <= end.timestamp() - close <= 300
        or exit_at > "15:01"
    ):
        raise ValueError(
            "Expected CE or PE and exit 2–5 minutes after next close by 15:01 IST"
        )
    for exchange in ("NSE", "NFO"):
        session = calendar.default_calendar().session_info(exchange, day)
        if (
            not session
            or session.hours_unverified
            or session.open != opening * 10**9
            or session.close <= end.timestamp() * 10**9
        ):
            raise ValueError("Expected a regular NSE and NFO session")
    config = settings(
        dict(
            exit_at=exit_at,
            max_trades_per_day=1,
            entry_until=(end - timedelta(minutes=1)).strftime("%H:%M"),
        )
    )
    sid = ids[("CE", "PE").index(side)]
    marker = Path.home() / ".prism" / f"smoke-{day}.json"
    _preflight(client, ids, config, day)
    with rms.ownership(ids, day, "diagnostic"):
        if marker.exists():
            raise RuntimeError("Diagnostic already attempted this session")
        sleep(max(0, close + 2 - now()))
        _minutes(client, day.isoformat(), opening, close)
        _preflight(client, ids, config, day)
        rms._fresh(close, clock=now)
        marker.parent.mkdir(exist_ok=True, mode=0o700)
        # Exclusive creation survives crashes and ambiguous start responses.
        with marker.open("x") as file:
            json.dump(dict(strategy_id=sid, close=close, exit_at=exit_at), file)
        run_id = rms._start(client, sid, close)
        while True:
            result = verify_run(client, sid, run_id)
            if result["status"] != "pending" or now() >= end.timestamp() + 90:
                return result | dict(diagnostic=True, candle_close=close)
            sleep(3)
