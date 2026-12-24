"""Single-owner sandbox Analyzer session orchestration and release launcher (Tasks 10 & 11).

Keeps history warm-up, clock deadline supervision, and package verification in one
thin module wrapping `PaperEngine`. Never enables live execution or opens order
clients inside pure rule/preparation/reporting code.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from prism.core.decisions import IST, ts_to_ist_date, ts_to_ist_time
from prism.live.paper_runner import PaperEngine


def _to_ist_datetime(now_ts: float) -> datetime:
    return datetime.fromtimestamp(float(now_ts), tz=IST)


def launch_from_package(
    pkg_dir: Path | str,
    *,
    auth_path: Path | str | None = None,
    account: str | None = None,
    session_date: str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Validate frozen release manifest and scoped sandbox authorization; fail closed."""
    import json
    from prism.export import verify_package_manifest

    manifest = verify_package_manifest(Path(pkg_dir))
    if manifest.get("execution_owner", "prism") != "prism":
        raise PermissionError("Prism cannot authorize a session for an externally managed package")
    if manifest.get("offline_only"):
        raise PermissionError(
            f"Package {manifest.get('strategy_id')!r} is offline_only and cannot start a session"
        )
    if auth_path is None:
        raise PermissionError(
            "Session startup requires explicit human authorization bound to account, date, and package fingerprint. "
            "Gate 1 remains HOLD; live execution is disabled."
        )
    auth_file = Path(auth_path)
    if not auth_file.is_file():
        raise PermissionError(f"Authorization file not found: {auth_file}")
    auth = json.loads(auth_file.read_text(encoding="utf-8"))
    if auth.get("mode") != "sandbox" or auth.get("live_enabled") is not False:
        raise PermissionError("Authorization must specify mode='sandbox' and live_enabled=false")
    if auth.get("strategy_id") != manifest.get("strategy_id"):
        raise PermissionError("Authorization strategy_id mismatch")
    if auth.get("package_fingerprint") != manifest.get("config_fingerprint"):
        raise PermissionError("Authorization package_fingerprint mismatch")
    if account is not None and auth.get("account") != account:
        raise PermissionError("Authorization account mismatch")
    if session_date is not None and auth.get("session_date") != session_date:
        raise PermissionError("Authorization session_date mismatch")
    expires_at = auth.get("expires_at_ts")
    if expires_at is None or (now_ts is not None and float(now_ts) >= float(expires_at)):
        raise PermissionError("Authorization expired or missing expires_at_ts")
    return {"status": "authorized_audit_only", "manifest": manifest, "session_started": False, "live_enabled": False}


def run_paper_session(
    engine: PaperEngine,
    source: Any,
    clock: Callable[[], float],
    session_date: str,
) -> dict[str, Any]:
    """Supervise one single-owner sandbox PaperEngine session with injected source & clock.

    Expected `source` protocol (duck-typed for fakes and live adapters):
      - `backfill_bars(session_date: str, now_ts: float) -> list[dict]` (optional)
      - `iter_events(session_date: str) -> Iterable[dict]` yielding events with optional
        keys `quotes` (dict[sym, {bid, ask, ltp, quote_ts, receipt_ts?}]) and `spot` (dict).
    Only the injected clock can establish dispatch time.
    """
    if engine.dispatcher.env != "sandbox" or engine.dispatcher.gateway.expected_mode != "sandbox":
        raise PermissionError("run_paper_session strictly permits sandbox mode only")

    start_res = engine.start(session_date)
    if not start_res.get("ok"):
        return {
            "status": "BLOCKED",
            "reason": start_res.get("reason", "start_reconcile_failed"),
            "start": start_res,
            "events_processed": 0,
            "end_of_day": None,
            "live_enabled": False,
        }

    # Only the owner thread touches the dispatcher. A blocked market read must
    # never prevent the owner from enforcing its deadlines.
    from queue import Empty, Queue
    from threading import Event, Thread

    inbox = Queue(maxsize=1)
    stopped = Event()
    now_start = float(clock())

    def publish(kind, value):
        from queue import Full
        while not stopped.is_set():
            try:
                inbox.put((kind, value), timeout=0.25)
                return True
            except Full:
                continue
        return False

    def read_market():
        try:
            if hasattr(source, "backfill_bars"):
                if not publish("history", list(source.backfill_bars(session_date, now_start))):
                    return
            if hasattr(source, "iter_events"):
                for event in source.iter_events(session_date):
                    if not publish("event", event):
                        return
            publish("done", None)
        except Exception as exc:
            publish("error", exc)

    events_processed = 0
    outcomes: list[dict[str, Any]] = []
    deadline_res = None
    Thread(target=read_market, daemon=True, name="prism-market-reader").start()
    try:
        while True:
            try:
                kind, ev = inbox.get(timeout=0.25)
            except Empty:
                kind, ev = "timer", None
            ev_now = float(clock())
            now = _to_ist_datetime(ev_now)
            if now.date().isoformat() != session_date:
                raise RuntimeError("Session clock date mismatch")
            if kind == "error":
                raise ev
            if kind == "done":
                break
            if kind == "history" and ev:
                engine.backfill_spot(ev, now_ts=ev_now)
            if kind != "event":
                if now.time() >= engine._exit_at:
                    deadline_res = engine.tick_deadline(session_date, now_ist=now)
                    if now.time() >= engine._cutoff_at or deadline_res["status"] == "flat":
                        break
                continue
            for sym, q in (ev.get("quotes") or {}).items():
                engine.on_option_quote(
                    sym,
                    bid=float(q["bid"]),
                    ask=float(q["ask"]),
                    ltp=float(q["ltp"]),
                    quote_ts=float(q["quote_ts"]),
                    receipt_ts=float(q.get("receipt_ts", q["quote_ts"])),
                )
            if now.time() >= engine._exit_at:
                deadline_res = engine.tick_deadline(session_date, now_ist=now)
            if "spot" in ev and ev["spot"] is not None:
                res = engine.on_spot_bar(ev["spot"], now_ts=ev_now)
                outcomes.append(res)
            else:
                # Independent deadline tick even when no Spot bars arrive.
                dl = deadline_res or engine.tick_deadline(session_date, now_ist=now)
                outcomes.append({"status": "deadline_tick", "deadline": dl})
            events_processed += 1
            if now.time() >= engine._cutoff_at:
                break
    finally:
        stopped.set()

    # Always enforce end-of-session deadline even on a completely silent feed.
    now_end = float(clock())
    end_dt = _to_ist_datetime(now_end)
    if deadline_res is None and ts_to_ist_date(int(now_end)) == session_date and ts_to_ist_time(int(now_end)) >= engine._exit_at:
        deadline_res = engine.tick_deadline(session_date, now_ist=end_dt)

    eod = engine.end_of_day_summary(session_date)
    return {
        "status": eod["status"],
        "start": start_res,
        "events_processed": events_processed,
        "outcomes": outcomes,
        "deadline": deadline_res,
        "end_of_day": eod,
        "live_enabled": False,
    }


__all__ = ["launch_from_package", "run_paper_session"]
