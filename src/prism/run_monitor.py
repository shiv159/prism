"""Read-only run evidence shared by both standalone Analyzer hosts."""

import json
from datetime import datetime, time, timedelta, timezone
from math import isfinite as _monitor_finite
from threading import Thread
from time import sleep as _monitor_sleep, time as _monitor_now


def _positive_fill(value):
    return type(value) in (int, float) and _monitor_finite(value) and value > 0


# Batch leg exits default to a manual run stop. Require the risk decision too.
_EXITS = {
    "exit_sl": ("manual", "leg_sl_hit"),
    "exit_target": ("manual", "leg_target_hit"),
    "exit_close_all": ("scheduler", "run_stop_requested"),
    "exit_eod": ("eod", "run_stop_requested"),
    "exit_overall_sl": ("overall_sl", "overall_sl_hit"),
    "exit_overall_target": ("overall_target", "overall_target_hit"),
    "exit_lock_profit": ("lock_profit", "lock_profit_triggered"),
}


def _rows(reply):
    if reply.get("status") != "success" or not isinstance(reply.get("data"), list):
        raise ValueError("Unavailable RMS evidence")
    return reply["data"]


def verify_run(client, strategy_id, run_id):
    key = dict(strategy_id=strategy_id, run_id=run_id)
    evidence = dict(key, status="failed")
    try:
        runs = _rows(client.strategyruns(strategy_id=strategy_id, limit=500))
        (run,) = [r for r in runs if r["id"] == run_id]
        if run["strategy_id"] != strategy_id or run["mode"] != "sandbox":
            raise ValueError
        orders = _rows(client.strategyorders(**key))
        events = _rows(client.strategyevents(**key, limit=500))
        status = client.strategystatus(strategy_id=strategy_id)
        data = status["data"]
        if (
            status["status"] != "success"
            or data.get("live_enabled") is not False
            or data["id"] != strategy_id
            or any(o["run_id"] != run_id for o in orders)
            or any(
                e["strategy_id"] != strategy_id or e["run_id"] != run_id for e in events
            )
        ):
            raise ValueError
        kinds = [e["kind"] for e in events]
        flat = (
            data["status"] == "stopped"
            and data["current_run_id"] is None
            and status["run"] is None
        )
        evidence.update(
            orders=orders,
            events=kinds,
            flat=flat,
            stopped_at=run["stopped_at"],
            stop_reason=run.get("stop_reason"),
            pnl_realized=run.get("pnl_realized"),
        )
        if any(o["status"] in ("rejected", "cancelled") for o in orders) or any(
            e.get("severity") == "critical" for e in events
        ):
            return evidence | dict(reason="Rejected order or critical RMS event")
        if not run["stopped_at"]:
            if data.get("exit_time") and run.get("started_at"):
                start = datetime.fromisoformat(run["started_at"])
                if start.tzinfo is None:
                    raise ValueError("Missing run timezone")
                ist = timezone(timedelta(hours=5, minutes=30))
                cutoff = datetime.combine(
                    start.astimezone(ist).date(),
                    time.fromisoformat(data["exit_time"]),
                    ist,
                )
                if _monitor_now() > cutoff.timestamp() + 90:
                    return evidence | dict(
                        status="failed", reason="RMS exit overdue. Inspect OpenAlgo"
                    )
            return evidence | dict(status="pending", reason="Awaiting terminal RMS run")
        if not flat:
            return evidence | dict(reason="Strategy is not flat")
        entry, exit_order = orders
        entered, exited, stopped = (
            datetime.fromisoformat(value)
            for value in (
                entry["filled_at"],
                exit_order["filled_at"],
                run["stopped_at"],
            )
        )
        if entered.tzinfo is None or not entered <= exited <= stopped:
            raise ValueError("Unverified fill chronology")
        if (
            entry["kind"] != "entry"
            or entry["action"] != "BUY"
            or exit_order["action"] != "SELL"
            or any(
                not entry[k] or entry[k] != exit_order[k]
                for k in (
                    "leg_id",
                    "symbol",
                    "position_ref",
                    "qty",
                    "exchange",
                    "product",
                )
            )
            or entry["broker_order_id"] == exit_order["broker_order_id"]
            or any(
                o["status"] != "complete"
                or not o["broker_order_id"]
                or not o["filled_at"]
                or not _positive_fill(o["qty"])
                or o["filled_qty"] != o["qty"]
                or not _positive_fill(o["avg_fill_price"])
                for o in orders
            )
        ):
            return evidence | dict(reason="Unmatched or incomplete fills")
        reason, event = _EXITS[exit_order["kind"]]
        if (
            reason != run["stop_reason"]
            or not any(
                e["kind"] == event
                and (reason != "manual" or e.get("leg_id") == entry["leg_id"])
                for e in events
            )
            or "run_stopped" not in kinds
        ):
            return evidence | dict(reason="Unconfirmed RMS exit")
        return evidence | dict(status="passed")
    except (KeyError, ValueError, TypeError, AttributeError):
        return evidence | dict(reason="Missing or inconsistent sandbox evidence")


def _watch_run(client, sid, run_id):
    last = None
    while True:
        # Allow for four 5s SDK timeouts before the next decision.
        second = _monitor_now() % 60
        if second < 6 or second >= 38:
            _monitor_sleep((6 - second) % 60)
        if getattr(getattr(client, "client", None), "is_closed", False) is True:
            return
        try:
            report = verify_run(client, sid, run_id)
        except Exception:
            # Network errors may include request credentials. Never log them.
            report = dict(
                strategy_id=sid,
                run_id=run_id,
                status="pending",
                reason="RMS verification unavailable",
            )
        if report != last:
            print(
                json.dumps(dict(report, event="sandbox_verification"), default=str),
                flush=True,
            )
            last = report
        if report["status"] != "pending":
            return
        _monitor_sleep(10)


def monitor(client, sid, run_id):
    """Start one observer after the host has persisted its sandbox receipt."""
    thread = Thread(target=_watch_run, args=(client, sid, run_id), daemon=True)
    thread.start()
    return thread
