"""Live candle normalization, freshness, overlap merge, and silence supervision.

Session orchestration (``run_strategy_session``) is layered onto this module in Task 7.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import queue
from typing import Any
from uuid import uuid4

import pandas as pd

from prism.core.context import compute_decision_id, strategy_fingerprint
from prism.core.decisions import (
    IST,
    MINUTE_SECONDS,
    is_entry_window_open,
    parse_hhmm,
    ts_to_ist_date,
    ts_to_ist_time,
)
from prism.core.reference import option_round_trip_cost_breakdown
from prism.core.registry import (
    StrategyDefinition,
    build_strategy_instance,
    can_enter,
    load_strategy_registry,
)
from prism.data.expiry_map import session_contracts
from prism.live.bar_builder import CompletedBar, MinuteBarBuilder
from prism.live.rms_client import (
    RmsClient,
    RmsError,
    RmsOwnershipError,
    RmsValidationError,
    classify_order,
    filter_runs_by_ist_date,
    validate_pair_config,
    verify_started_run,
)
from prism.live.state import (
    DuplicateIntentError,
    IntentKey,
    SessionStateStore,
    StateCorruptionError,
)

_SESSION_OPEN_IST = time(9, 15)


def normalize_history(
    frame: pd.DataFrame,
    *,
    now_ts: float | None = None,
    symbol: str = "NIFTY",
) -> list[dict]:
    """Normalize SDK history with timezone-aware index into validated closed 1m bar dicts."""
    if frame is None:
        raise ValueError("history frame is None")
    if frame.empty:
        return []
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError("history frame must have a timezone-aware DatetimeIndex")

    required = {"open", "high", "low", "close"}
    missing = required - {str(c).lower() for c in frame.columns}
    if missing:
        raise ValueError(f"history frame missing columns: {sorted(missing)}")

    col_map = {str(c).lower(): c for c in frame.columns}
    sym = str(symbol).upper()
    bars_by_ts: dict[int, dict] = {}

    for idx_val, row in frame.sort_index().iterrows():
        epoch_f = idx_val.tz_convert("UTC").timestamp()
        if not math.isfinite(epoch_f):
            raise ValueError("history timestamp is non-finite")
        bar_ts = int(epoch_f)
        if bar_ts % MINUTE_SECONDS != 0:
            raise ValueError(f"history bar timestamp must align to minute boundary, got {bar_ts}")
        if now_ts is not None and bar_ts + MINUTE_SECONDS > float(now_ts):
            # Exclude forming bar whose close has not elapsed yet.
            continue

        o = float(row[col_map["open"]])
        h = float(row[col_map["high"]])
        l = float(row[col_map["low"]])
        c = float(row[col_map["close"]])
        v = float(row[col_map["volume"]]) if "volume" in col_map else 0.0
        if not all(math.isfinite(x) for x in (o, h, l, c, v)):
            raise ValueError(f"history bar at {bar_ts} has non-finite OHLCV")
        if l <= 0.0 or v < 0.0 or h < max(o, c) or l > min(o, c):
            raise ValueError(f"history bar at {bar_ts} has invalid OHLCV")

        cand = {
            "symbol": sym,
            "ts": bar_ts,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "source": "backfill",
        }
        prev = bars_by_ts.get(bar_ts)
        if prev is not None and any(abs(prev[k] - cand[k]) > 1e-6 for k in ("open", "high", "low", "close")):
            raise ValueError(f"conflicting duplicate history bar at {bar_ts}")
        bars_by_ts[bar_ts] = cand

    return [bars_by_ts[ts] for ts in sorted(bars_by_ts)]


def validate_history_availability(
    bars: list[dict],
    *,
    session_date: str,
    now_ts: float,
    require_prior_session: bool = False,
) -> tuple[bool, str]:
    """Validate opening/prior-session history availability while allowing pre-open starts."""
    now_ist = datetime.fromtimestamp(float(now_ts), tz=timezone.utc).astimezone(IST)
    y, m, d = map(int, session_date.split("-"))
    open_ts = int(datetime(y, m, d, _SESSION_OPEN_IST.hour, _SESSION_OPEN_IST.minute, tzinfo=IST).timestamp())

    prior_bars = [b for b in bars if ts_to_ist_date(int(b["ts"])) < session_date]
    if require_prior_session and not prior_bars:
        return False, "missing_prior_session"

    if now_ist.date().isoformat() == session_date and now_ist.time() < _SESSION_OPEN_IST:
        return True, "pre_open"

    today_bars = [b for b in bars if ts_to_ist_date(int(b["ts"])) == session_date]
    if not today_bars:
        return False, "history_empty"
    ts_set = {int(b["ts"]) for b in today_bars}
    if open_ts not in ts_set:
        return False, "missing_opening_bar"
    return True, "ok"


def is_bar_fresh(bar_ts: int, *, now_ts: float, max_age_seconds: float = 5.0) -> bool:
    """Return True iff ``bar_ts`` is a valid closed minute with close age in ``[0, max_age_seconds]``."""
    if isinstance(bar_ts, bool) or not isinstance(bar_ts, int):
        return False
    if bar_ts <= 0 or bar_ts % MINUTE_SECONDS != 0:
        return False
    if not math.isfinite(float(now_ts)) or max_age_seconds < 0.0:
        return False
    close_ts = bar_ts + MINUTE_SECONDS
    age = float(now_ts) - float(close_ts)
    return 0.0 <= age <= float(max_age_seconds)


def merge_history_and_closed(
    history_bars: Iterable[dict],
    newly_closed: Iterable[CompletedBar],
    *,
    tol: float = 1e-6,
) -> tuple[list[dict], list[int]]:
    """Merge history and buffered live closes by timestamp, returning ``(ordered_bars, conflict_ts)``."""
    merged: dict[int, dict] = {}
    conflicts: list[int] = []

    for b in history_bars:
        ts = int(b["ts"])
        merged[ts] = dict(b)

    for cb in newly_closed:
        ts = int(cb.ts)
        cand = {
            "symbol": cb.symbol,
            "ts": ts,
            "open": float(cb.open),
            "high": float(cb.high),
            "low": float(cb.low),
            "close": float(cb.close),
            "volume": float(cb.volume),
            "source": cb.source,
        }
        prev = merged.get(ts)
        if prev is not None:
            if any(abs(float(prev[k]) - cand[k]) > tol for k in ("open", "high", "low", "close")):
                conflicts.append(ts)
            continue
        merged[ts] = cand

    return [merged[ts] for ts in sorted(merged)], sorted(set(conflicts))


class FeedSilenceWatchdog:
    """Independent timer-based silence detector (triggers even with zero incoming ticks)."""

    def __init__(self, *, max_silence_seconds: float = 180.0, started_ts: float) -> None:
        if max_silence_seconds <= 0.0:
            raise ValueError("max_silence_seconds must be positive")
        self.max_silence_seconds = float(max_silence_seconds)
        self.last_tick_ts = float(started_ts)

    def record_tick(self, now_ts: float) -> None:
        ts = float(now_ts)
        if ts > self.last_tick_ts:
            self.last_tick_ts = ts

    def silence_seconds(self, now_ts: float) -> float:
        return max(0.0, float(now_ts) - self.last_tick_ts)

    def is_silent(self, now_ts: float) -> bool:
        return self.silence_seconds(now_ts) >= self.max_silence_seconds


def _compute_realized_net_pnl_paise(
    orders: Iterable[dict[str, Any]],
    *,
    trade_date: str,
) -> tuple[bool, int]:
    """Compute matched realized net P&L in integer paise from filled orders.

    Uses Decimal arithmetic and deducts explicit order fees/charges when present
    or OpenAlgo's dated ``option_round_trip_cost_breakdown`` otherwise. Returns
    ``(False, 0)`` if prices/quantities are invalid or contracts do not balance.
    """
    from decimal import InvalidOperation

    buys: dict[str, list[tuple[Decimal, int]]] = {}
    sells: dict[str, list[tuple[Decimal, int]]] = {}
    explicit_charges = Decimal("0")
    has_explicit_charges = False

    for order in orders:
        if not isinstance(order, dict):
            return False, 0
        try:
            filled = int(order.get("filled_quantity", 0) or 0)
        except (TypeError, ValueError):
            return False, 0
        if filled <= 0:
            continue
        sym = str(order.get("symbol", "")).strip().upper()
        prod = str(order.get("product", "")).strip().upper()
        action = str(order.get("action", "")).strip().upper()
        if not sym or not prod or action not in ("BUY", "SELL"):
            return False, 0
        raw_px = order.get("average_price")
        if raw_px is None:
            raw_px = order.get("fill_price")
        if raw_px is None:
            return False, 0
        try:
            px = Decimal(str(raw_px))
        except (InvalidOperation, ValueError):
            return False, 0
        if not px.is_finite() or px <= Decimal("0"):
            return False, 0
        key = f"{sym}:{prod}"
        if action == "BUY":
            buys.setdefault(key, []).append((px, filled))
        else:
            sells.setdefault(key, []).append((px, filled))
        for fee_key in ("charges", "fees", "total_charges"):
            if order.get(fee_key) is not None:
                try:
                    explicit_charges += Decimal(str(order[fee_key]))
                    has_explicit_charges = True
                except (InvalidOperation, ValueError):
                    return False, 0

    all_keys = sorted(set(buys.keys()) | set(sells.keys()))
    if not all_keys:
        return True, 0

    gross = Decimal("0")
    est_charges = Decimal("0")
    for key in all_keys:
        b_list = buys.get(key, [])
        s_list = sells.get(key, [])
        b_qty = sum(q for _, q in b_list)
        s_qty = sum(q for _, q in s_list)
        if b_qty != s_qty or b_qty <= 0:
            return False, 0
        b_val = sum((p * Decimal(q) for p, q in b_list), Decimal("0"))
        s_val = sum((p * Decimal(q) for p, q in s_list), Decimal("0"))
        gross += s_val - b_val
        if not has_explicit_charges:
            avg_b = float(b_val / Decimal(b_qty))
            avg_s = float(s_val / Decimal(s_qty))
            est_charges += Decimal(
                str(option_round_trip_cost_breakdown(avg_b, avg_s, b_qty, trade_date=trade_date)["total"])
            )

    net_rupees = gross - (explicit_charges if has_explicit_charges else est_charges)
    return True, int((net_rupees * Decimal("100")).quantize(Decimal("1")))


def reconcile_positions_and_fills(
    orders: Iterable[dict[str, Any]],
    positions: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Verify open orders == 0 and net fills agree with positions at zero PER (symbol, product)."""
    open_orders = 0
    fill_net: dict[str, int] = {}
    pos_net: dict[str, int] = {}

    for order in orders:
        cls = classify_order(order)
        if cls in ("PENDING", "PARTIAL", "UNKNOWN"):
            open_orders += 1
        try:
            filled = int(order.get("filled_quantity", 0) or 0)
        except (TypeError, ValueError):
            open_orders += 1
            continue
        if filled > 0:
            sym = str(order.get("symbol", "")).strip().upper()
            prod = str(order.get("product", "")).strip().upper()
            key = f"{sym}:{prod}"
            action = str(order.get("action", "")).strip().upper()
            sign = 1 if action == "BUY" else (-1 if action == "SELL" else 0)
            if sign == 0 or not sym or not prod:
                open_orders += 1
            else:
                fill_net[key] = fill_net.get(key, 0) + sign * filled

    for pos in positions:
        sym = str(pos.get("symbol", "")).strip().upper()
        prod = str(pos.get("product", "")).strip().upper()
        try:
            qty = int(pos.get("quantity", 0) or 0)
        except (TypeError, ValueError):
            open_orders += 1
            continue
        if sym or prod or qty:
            key = f"{sym}:{prod}"
            pos_net[key] = pos_net.get(key, 0) + qty

    all_keys = sorted(set(fill_net.keys()) | set(pos_net.keys()))
    non_zero = [k for k in all_keys if fill_net.get(k, 0) != 0 or pos_net.get(k, 0) != 0]
    mismatches = [k for k in all_keys if fill_net.get(k, 0) != pos_net.get(k, 0)]
    ok = (open_orders == 0) and (not non_zero) and (not mismatches)
    return {
        "ok": ok,
        "open_orders": open_orders,
        "fill_net_by_contract": fill_net,
        "position_net_by_contract": pos_net,
        "non_zero_contracts": non_zero,
        "mismatches": mismatches,
    }


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        out = value
        for sec in secrets:
            if sec:
                out = out.replace(sec, "<redacted>")
        return out
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    return value


def _write_session_artifacts(
    session_dir: Path,
    *,
    spot_bars: list[dict[str, Any]],
    audit_events: list[dict[str, Any]],
    rms_orders: dict[str, Any],
    rms_runs: dict[str, Any],
    reconciliation: dict[str, Any],
    qualification: dict[str, Any],
    heartbeat: dict[str, Any],
    secrets: tuple[str, ...],
) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    spot_cols = ["ts", "open", "high", "low", "close", "volume"]
    pd.DataFrame(spot_bars, columns=spot_cols).to_csv(session_dir / "recorded_spot_1m.csv", index=False)
    audit_lines = [json.dumps(_redact(ev, secrets), sort_keys=True, default=str) for ev in audit_events]
    (session_dir / "session_audit.jsonl").write_text("\n".join(audit_lines) + ("\n" if audit_lines else ""), encoding="utf-8")
    (session_dir / "rms_orders.json").write_text(json.dumps(_redact(rms_orders, secrets), indent=2, sort_keys=True, default=str), encoding="utf-8")
    (session_dir / "rms_runs.json").write_text(json.dumps(_redact(rms_runs, secrets), indent=2, sort_keys=True, default=str), encoding="utf-8")
    (session_dir / "reconciliation.json").write_text(json.dumps(_redact(reconciliation, secrets), indent=2, sort_keys=True, default=str), encoding="utf-8")
    (session_dir / "qualification.json").write_text(json.dumps(_redact(qualification, secrets), indent=2, sort_keys=True, default=str), encoding="utf-8")
    (session_dir / "heartbeat.json").write_text(json.dumps(_redact(heartbeat, secrets), indent=2, sort_keys=True, default=str), encoding="utf-8")


def run_strategy_session(
    config_path: Path | str,
    strategy_id: str,
    ce_rms_id: int,
    pe_rms_id: int,
    mode: str = "sandbox",
    *,
    data_dir: Path | str | None = None,
    rms_client: RmsClient | None = None,
    history_frame: pd.DataFrame | None = None,
    events: Iterable[dict[str, Any]] | None = None,
    session_date: str | None = None,
    start_now_ts: float | None = None,
    expected_expiry: date | None = None,
    alert_fn: Callable[[str], None] | None = None,
    clock_fn: Callable[[], float] | None = None,
    max_silence_seconds: float = 180.0,
    max_bar_age_seconds: float = 5.0,
    account_alias: str = "sandbox",
) -> int:
    """Run one sandbox-only strategy session orchestrating CE/PE Strategy RMS IDs.

    Returns 0 strictly when both RMS runs are inactive, zero open orders remain,
    per-(symbol, product) fills and positions agree at zero, and no halt or
    critical recovery error occurred. Otherwise writes incident artifacts, alerts,
    and returns 2.
    """
    if str(mode).strip().lower() != "sandbox":
        return 2

    reg = load_strategy_registry(config_path)
    matches = [s for s in reg.strategies if s.id == strategy_id]
    if len(matches) != 1:
        return 2
    cfg: StrategyDefinition = matches[0]
    if cfg.live_enabled:
        return 2

    base_dir = Path(data_dir) if data_dir is not None else Path(os.environ.get("PRISM_DATA_DIR", "prism-runtime"))
    now_ts = float(start_now_ts) if start_now_ts is not None else datetime.now(timezone.utc).timestamp()
    sess_date = str(session_date) if session_date is not None else ts_to_ist_date(int(now_ts))
    resolved_expiry: date | None = expected_expiry
    if resolved_expiry is None:
        try:
            sc_map = session_contracts(sess_date, sess_date, underlying=cfg.underlying)
            if sess_date in sc_map:
                resolved_expiry = sc_map[sess_date].expiry
        except Exception:
            resolved_expiry = None
    pair_key = f"{int(ce_rms_id)}:{int(pe_rms_id)}"
    session_dir = base_dir / "sessions" / f"{sess_date}-{uuid4().hex[:8]}"
    audit: list[dict[str, Any]] = []
    secret_vals: tuple[str, ...] = (getattr(rms_client, "_api_key", ""),) if rms_client is not None else ()

    def emit_alert(message: str) -> None:
        red = str(_redact(message, secret_vals))
        audit.append({"event": "alert", "message": red, "ts": now_ts})
        if alert_fn is not None:
            alert_fn(red)

    if rms_client is None:
        emit_alert("rms_client_not_configured")
        return 2
    if resolved_expiry is None:
        emit_alert("missing_expected_expiry")
        return 2

    state_path = base_dir / "state.sqlite"
    lock_path = base_dir / "runner.lock"
    cfg_fp = strategy_fingerprint(cfg, reg.execution)
    entry_until = parse_hhmm(cfg.entry_until, "entry_until")
    exit_at = parse_hhmm(cfg.exit_at, "exit_at")
    cutoff_at = parse_hhmm(cfg.square_off_cutoff, "square_off_cutoff")
    bound = build_strategy_instance(cfg, resolved_expiry.isoformat())

    rms_runs_snapshot: dict[str, Any] = {"ce": [], "pe": []}
    rms_orders_snapshot: dict[str, Any] = {"ce": [], "pe": []}
    all_orders_flat: list[dict[str, Any]] = []
    positions_snapshot: list[dict[str, Any]] = []
    critical_errors: list[str] = []
    config_snapshot: dict[str, Any] = {}
    builder = MinuteBarBuilder()
    watchdog = FeedSilenceWatchdog(max_silence_seconds=max_silence_seconds, started_ts=now_ts)
    last_bar_q: queue.SimpleQueue[tuple[CompletedBar, float]] = queue.SimpleQueue()
    hist_bars: list[dict[str, Any]] = []

    try:
        store = SessionStateStore(state_path, lock_path=lock_path, lock_timeout=0.5).acquire()
    except (TimeoutError, StateCorruptionError) as exc:
        emit_alert(f"state_acquire_failed:{type(exc).__name__}")
        return 2

    try:
        recovery = store.recover_on_startup(sess_date)
        audit.append({"event": "startup_recovery", "recovery": recovery, "ts": now_ts})
        if recovery["unknown_intents"] or recovery["halted"]:
            emit_alert(f"recovery_halted:{recovery.get('halt_reason') or 'unknown_intents'}")

        # Validate both RMS definitions before warm-up or starting anything.
        try:
            ce_st = rms_client.status(int(ce_rms_id))
            pe_st = rms_client.status(int(pe_rms_id))
            require_idle = not bool(recovery["unresolved_exposure"])
            config_snapshot = validate_pair_config(
                ce_st,
                pe_st,
                cfg,
                ce_rms_id=int(ce_rms_id),
                pe_rms_id=int(pe_rms_id),
                require_idle=require_idle,
            )
            audit.append({"event": "rms_config_validated", "snapshot": config_snapshot, "ts": now_ts})
        except (RmsError, RmsValidationError, RmsOwnershipError) as exc:
            err_msg = f"rms_config_invalid:{exc}"
            critical_errors.append(err_msg)
            store.set_halt(sess_date, err_msg)
            emit_alert(err_msg)
            qual = {"passed": False, "reason": err_msg, "live_enabled": False, "session_date": sess_date}
            _write_session_artifacts(
                session_dir,
                spot_bars=[],
                audit_events=audit,
                rms_orders=rms_orders_snapshot,
                rms_runs=rms_runs_snapshot,
                reconciliation={"ok": False, "reason": err_msg},
                qualification=qual,
                heartbeat={"ts": now_ts, "status": "halted", "reason": err_msg},
                secrets=secret_vals,
            )
            return 2

        # Reconcile both RMS IDs, runs, orders, and positions BEFORE warm-up when resuming unresolved exposure.
        if recovery["unresolved_exposure"]:
            try:
                rec_orders: list[dict[str, Any]] = []
                rec_pos = rms_client.positionbook()
                for sid in (int(ce_rms_id), int(pe_rms_id)):
                    r_list = rms_client.runs(sid)
                    for r_obj in r_list:
                        rid = r_obj.get("run_id")
                        if rid is not None:
                            rec_orders.extend(rms_client.orders(sid, int(rid)))
                rec_check = reconcile_positions_and_fills(rec_orders, rec_pos)
                audit.append({"event": "startup_rms_reconcile", "ok": rec_check["ok"], "ts": now_ts})
            except (RmsError, RmsValidationError) as exc:
                msg = f"startup_reconcile_failed:{exc}"
                critical_errors.append(msg)
                store.set_halt(sess_date, msg)
                emit_alert(msg)

        # History backfill (failure never abandons unresolved exposure).
        try:
            raw_hist = normalize_history(history_frame, now_ts=now_ts, symbol=cfg.underlying) if history_frame is not None else []
            ok_hist, hist_reason = validate_history_availability(
                raw_hist,
                session_date=sess_date,
                now_ts=now_ts,
                require_prior_session=bool(bound.requirements.prior_trading_sessions > 0),
            )
            if not ok_hist:
                raise ValueError(hist_reason)
            bf_rep = builder.apply_backfill(cfg.underlying, raw_hist, now_ts=now_ts)
            hist_bars, merge_conflicts = merge_history_and_closed(raw_hist, bf_rep["newly_closed_bars"])
            if merge_conflicts or bf_rep["missing_bars"] or bf_rep["conflicting_bars"]:
                store.set_halt(sess_date, "history_gap_or_conflict")
                emit_alert("history_gap_or_conflict")
            for cb in bf_rep["newly_closed_bars"]:
                if builder.is_live_emittable(cb.ts, symbol=cb.symbol):
                    last_bar_q.put((cb, now_ts))
            audit.append({"event": "history_loaded", "bars": len(hist_bars), "ts": now_ts})
        except Exception as exc:
            err_msg = f"history_unavailable:{type(exc).__name__}:{exc}"
            critical_errors.append(err_msg)
            store.set_halt(sess_date, err_msg)
            emit_alert(err_msg)

        # Ingest event stream; queue closed bars for single decision worker outside tick callbacks.
        squareoff_checked = False

        def process_closed_queue(current_now: float) -> None:
            while not last_bar_q.empty():
                cb, _ = last_bar_q.get()
                if not builder.is_live_emittable(cb.ts, symbol=cb.symbol):
                    continue
                builder.mark_emitted(cb.symbol, cb.ts)

                if builder.has_gap_or_conflict(cb.symbol):
                    store.set_halt(sess_date, "intraday_gap_or_conflict")
                    emit_alert("intraday_gap_or_conflict")
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "intraday_gap_or_conflict"})
                    continue

                if watchdog.is_silent(current_now):
                    store.set_halt(sess_date, "feed_silence")
                    emit_alert("feed_silence")
                    continue

                if not is_bar_fresh(cb.ts, now_ts=current_now, max_age_seconds=max_bar_age_seconds):
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "stale_or_future_bar"})
                    continue

                if not is_entry_window_open(cb.ts + MINUTE_SECONDS, entry_until):
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "outside_entry_window"})
                    continue

                if not store.can_dispatch_new_intent(sess_date):
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "session_halted_or_unresolved"})
                    continue

                summ = store.get_session_summary(sess_date)
                net_pnl_dec = Decimal(summ["net_pnl_paise"]) / Decimal("100")
                if not can_enter(net_pnl_dec, summ["starts"], cfg):
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "daily_budget_or_trade_cap"})
                    continue

                frame = builder.history_frame(cfg.underlying)
                sigs = bound.evaluate_session(frame)
                matching = [s for s in sigs if int(s.ts) == int(cb.ts)]
                if not matching:
                    continue
                sig = matching[-1]
                target_rms_id = int(ce_rms_id) if sig.side == "CE" else int(pe_rms_id)
                dec_id = compute_decision_id(
                    session_date=sess_date,
                    strategy_id=cfg.id,
                    strategy_version=cfg.version,
                    config_fingerprint=cfg_fp,
                    underlying=cfg.underlying,
                    bar_ts=cb.ts,
                    direction=sig.direction,
                )
                ikey = IntentKey(
                    account_alias=account_alias,
                    mode="sandbox",
                    session_date=sess_date,
                    strategy_pair=pair_key,
                    signal_bar_ts=cb.ts,
                )
                exp_sym = f"{cfg.underlying}{resolved_expiry:%d%b%y}{sig.strike}{sig.side}".upper()

                # Final pre-send RMS pair idle check + live freshness recheck (strictly outside locks/callbacks).
                try:
                    ce_cur = rms_client.status(int(ce_rms_id))
                    pe_cur = rms_client.status(int(pe_rms_id))
                    validate_pair_config(
                        ce_cur,
                        pe_cur,
                        cfg,
                        ce_rms_id=int(ce_rms_id),
                        pe_rms_id=int(pe_rms_id),
                        require_idle=True,
                    )
                except (RmsError, RmsValidationError) as exc:
                    msg = f"pre_start_check_failed:{exc}"
                    store.set_halt(sess_date, msg)
                    critical_errors.append(msg)
                    emit_alert(msg)
                    continue
                fresh_now = float(clock_fn()) if clock_fn is not None else current_now
                if not is_bar_fresh(cb.ts, now_ts=fresh_now, max_age_seconds=max_bar_age_seconds):
                    audit.append({"event": "signal_rejected", "bar_ts": cb.ts, "reason": "stale_before_send"})
                    continue

                # Commit unique intent BEFORE calling RMS start!
                try:
                    store.record_intent(
                        ikey,
                        direction=sig.direction,
                        decision_id=dec_id,
                        expected_contract=exp_sym,
                        rms_strategy_id=target_rms_id,
                    )
                except DuplicateIntentError:
                    audit.append({"event": "duplicate_intent_blocked", "bar_ts": cb.ts, "decision_id": dec_id})
                    continue

                audit.append({"event": "intent_committed", "bar_ts": cb.ts, "decision_id": dec_id, "rms_id": target_rms_id, "side": sig.side})
                try:
                    run_payload = rms_client.start(target_rms_id, mode="sandbox")
                except (RmsError, RmsValidationError, RmsOwnershipError) as exc:
                    msg = f"rms_start_uncertain:{type(exc).__name__}"
                    store.mark_unknown(ikey, reason=msg)
                    critical_errors.append(msg)
                    emit_alert(msg)
                    continue

                run_id = run_payload.get("run_id")
                if run_id is None:
                    msg = "rms_start_missing_run_id"
                    store.mark_unknown(ikey, reason=msg)
                    critical_errors.append(msg)
                    emit_alert(msg)
                    continue

                store.transition(ikey, "ACTIVE", rms_run_id=int(run_id))
                ver = verify_started_run(
                    run_payload,
                    expected_expiry=resolved_expiry,
                    expected_strike=int(sig.strike),
                    expected_side=sig.side,
                    expected_qty=int(cfg.lots * cfg.lot_size),
                    strike_step=int(cfg.strike_step),
                    expected_underlying=cfg.underlying,
                    decision_spot=float(sig.decision_close),
                    fill_spot=float(cb.close),
                )
                audit.append({"event": "run_verified", "decision_id": dec_id, "verification": ver})
                if not ver["ok"]:
                    msg = f"run_mismatch:{ver['reason']}"
                    store.mark_unknown(ikey, reason=msg)
                    critical_errors.append(msg)
                    emit_alert(msg)
                    try:
                        rms_client.stop_owned(target_rms_id, int(run_id), mode="sandbox")
                        audit.append({"event": "stop_owned_requested", "rms_id": target_rms_id, "run_id": int(run_id)})
                    except (RmsError, RmsOwnershipError) as stop_exc:
                        critical_errors.append(f"stop_owned_failed:{stop_exc}")
                        emit_alert(f"stop_owned_failed:{stop_exc}")
                    continue

                # If venue already completed/flattened the run, compute realized net P&L in paise and transition to FLAT.
                try:
                    post_st = rms_client.status(target_rms_id)
                    run_orders = rms_client.orders(target_rms_id, int(run_id))
                    pos_now = rms_client.positionbook()
                    recon_now = reconcile_positions_and_fills(run_orders, pos_now)
                    if post_st.get("active_run_id") is None and recon_now["ok"]:
                        pnl_ok, net_paise = _compute_realized_net_pnl_paise(run_orders, trade_date=sess_date)
                        if not pnl_ok:
                            msg = "realized_pnl_uncomputable"
                            store.mark_unknown(ikey, reason=msg)
                            critical_errors.append(msg)
                            emit_alert(msg)
                        else:
                            store.transition(ikey, "EXIT_PENDING")
                            store.transition(ikey, "FLAT", net_pnl_paise=net_paise)
                            audit.append(
                                {"event": "run_reconciled_flat", "rms_id": target_rms_id, "run_id": int(run_id), "net_pnl_paise": net_paise}
                            )
                except (RmsError, RmsValidationError) as exc:
                    msg = f"post_start_reconcile_failed:{exc}"
                    store.mark_unknown(ikey, reason=msg)
                    critical_errors.append(msg)
                    emit_alert(msg)

        for ev in events or ():
            ev_now = float(ev.get("now_ts", now_ts))
            now_ts = ev_now
            if ev.get("kind") == "tick":
                watchdog.record_tick(ev_now)
                closed = builder.on_tick(
                    cfg.underlying,
                    float(ev["price"]),
                    float(ev["ts"]),
                    volume=float(ev.get("volume", 0.0)),
                    receipt_ts=ev_now,
                )
                if builder.has_gap_or_conflict(cfg.underlying):
                    store.set_halt(sess_date, "intraday_gap_or_conflict")
                    emit_alert("intraday_gap_or_conflict")
                for cb in closed:
                    last_bar_q.put((cb, ev_now))
                process_closed_queue(ev_now)
            elif ev.get("kind") == "timer":
                if watchdog.is_silent(ev_now) and ts_to_ist_time(int(ev_now)) < exit_at:
                    if not store.get_session_summary(sess_date)["halted"]:
                        store.set_halt(sess_date, "feed_silence")
                        emit_alert("feed_silence")

            now_t = ts_to_ist_time(int(ev_now))
            if now_t >= exit_at and not squareoff_checked:
                squareoff_checked = True
                audit.append({"event": "squareoff_cutoff_reached", "ts": ev_now})
                # Request stop ONLY for confirmed owned active runs, tracking EXIT_PENDING and reconciling to FLAT if flat.
                for item in store.unresolved_intents():
                    if item["status"] == "ACTIVE" and item["rms_run_id"] is not None:
                        ikey_sq = IntentKey(
                            account_alias=item["account_alias"],
                            mode=item["mode"],
                            session_date=item["session_date"],
                            strategy_pair=item["strategy_pair"],
                            signal_bar_ts=item["signal_bar_ts"],
                        )
                        try:
                            rms_client.stop_owned(int(item["rms_strategy_id"]), int(item["rms_run_id"]), mode="sandbox")
                            store.transition(ikey_sq, "EXIT_PENDING")
                            audit.append({"event": "squareoff_stop_owned", "rms_id": item["rms_strategy_id"], "run_id": item["rms_run_id"]})
                            post_sq = rms_client.status(int(item["rms_strategy_id"]))
                            sq_orders = rms_client.orders(int(item["rms_strategy_id"]), int(item["rms_run_id"]))
                            sq_pos = rms_client.positionbook()
                            if post_sq.get("active_run_id") is None and reconcile_positions_and_fills(sq_orders, sq_pos)["ok"]:
                                pnl_ok, net_paise = _compute_realized_net_pnl_paise(sq_orders, trade_date=sess_date)
                                if pnl_ok:
                                    store.transition(ikey_sq, "FLAT", net_pnl_paise=net_paise)
                                    audit.append({"event": "squareoff_reconciled_flat", "rms_id": item["rms_strategy_id"], "run_id": item["rms_run_id"], "net_pnl_paise": net_paise})
                        except (RmsError, RmsOwnershipError, RmsValidationError) as exc:
                            msg = f"squareoff_stop_failed:{exc}"
                            critical_errors.append(msg)
                            emit_alert(msg)
            if now_t >= cutoff_at:
                break

        # Final closure reconciliation across both RMS IDs (filtered to session IST date + owned unresolved run IDs).
        both_inactive = True
        owned_run_ids = {int(r["rms_run_id"]) for r in store.unresolved_intents() if r.get("rms_run_id") is not None}
        seen_order_ids: set[str] = set()
        try:
            for label, sid in (("ce", int(ce_rms_id)), ("pe", int(pe_rms_id))):
                st_end = rms_client.status(sid)
                if st_end.get("active_run_id") is not None or str(st_end.get("status", "")).lower() not in ("idle", "stopped", "flat", "completed"):
                    both_inactive = False
                runs_raw = rms_client.runs(sid)
                runs_today = filter_runs_by_ist_date(runs_raw, ist_date=sess_date, mode="sandbox")
                runs_sel = [r for r in runs_raw if r in runs_today or (r.get("run_id") is not None and int(r["run_id"]) in owned_run_ids)]
                rms_runs_snapshot[label] = runs_sel
                orders_for_sid: list[dict[str, Any]] = []
                for run_obj in runs_sel:
                    rid = run_obj.get("run_id")
                    if rid is not None:
                        r_orders = rms_client.orders(sid, int(rid))
                        for o in r_orders:
                            oid = str(o.get("order_id", ""))
                            if oid and oid in seen_order_ids:
                                continue
                            if oid:
                                seen_order_ids.add(oid)
                            orders_for_sid.append(o)
                            all_orders_flat.append(o)
                rms_orders_snapshot[label] = orders_for_sid
            positions_snapshot = rms_client.positionbook()
        except (RmsError, RmsValidationError) as exc:
            err_msg = f"closure_reconcile_error:{exc}"
            critical_errors.append(err_msg)
            store.set_halt(sess_date, err_msg)
            emit_alert(err_msg)
            both_inactive = False

        recon = reconcile_positions_and_fills(all_orders_flat, positions_snapshot)
        summ_end = store.get_session_summary(sess_date)
        passed = bool(
            both_inactive
            and recon["ok"]
            and not summ_end["halted"]
            and summ_end["unresolved_count"] == 0
            and not critical_errors
        )
        if not passed:
            emit_alert(
                f"qualification_failed:inactive={both_inactive}:recon_ok={recon['ok']}:"
                f"halted={summ_end['halted']}:unresolved={summ_end['unresolved_count']}"
            )
        qualification = {
            "passed": passed,
            "session_date": sess_date,
            "strategy_id": cfg.id,
            "ce_rms_id": int(ce_rms_id),
            "pe_rms_id": int(pe_rms_id),
            "both_inactive": both_inactive,
            "reconciliation_ok": recon["ok"],
            "halted": summ_end["halted"],
            "halt_reason": summ_end["halt_reason"],
            "starts": summ_end["starts"],
            "unresolved_count": summ_end["unresolved_count"],
            "critical_errors": critical_errors,
            "config_snapshot": config_snapshot,
            "live_enabled": False,
        }
        recorded_spot = builder.history_frame(cfg.underlying).to_dict(orient="records")
        _write_session_artifacts(
            session_dir,
            spot_bars=recorded_spot,
            audit_events=audit,
            rms_orders=rms_orders_snapshot,
            rms_runs=rms_runs_snapshot,
            reconciliation=recon,
            qualification=qualification,
            heartbeat={"ts": now_ts, "status": "closed" if passed else "incident", "live_enabled": False},
            secrets=secret_vals,
        )
        return 0 if passed else 2
    finally:
        store.close()


__all__ = [
    "FeedSilenceWatchdog",
    "is_bar_fresh",
    "merge_history_and_closed",
    "normalize_history",
    "reconcile_positions_and_fills",
    "run_strategy_session",
    "validate_history_availability",
]
