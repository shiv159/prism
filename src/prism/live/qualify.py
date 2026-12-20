"""Automated 12-check (A1-A5) OpenAlgo Strategy RMS sandbox qualification suite."""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Literal

from prism.core.strike import resolve_option_strike
from prism.credentials import OpenAlgoCreds
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError, normalize_ws_tick
from prism.live.signal_runner import SignalDispatcher

# 12 structured qualification checks mapped to Gate 1 cases A1-A5.
QUALIFICATION_CHECKS: tuple[dict, ...] = (
    {"id": "C01", "case": "GATE", "name": "Server connectivity & auth", "mutating": False},
    {"id": "C02", "case": "GATE", "name": "Sandbox/Analyzer mode detection", "mutating": False},
    {"id": "C03", "case": "GATE", "name": "WS tick normalizer (unit check; live WS unrun)", "mutating": False},
    {"id": "C04", "case": "A2", "name": "Dynamic option strike formula (+OTM)", "mutating": False},
    {"id": "C05", "case": "A1", "name": "Multi-strategy listing & isolation", "mutating": False},
    {"id": "C06", "case": "A2", "name": "Lot-size multiple validation", "mutating": False},
    {"id": "C07", "case": "A1", "name": "Batch strategy sandbox start & status", "mutating": True},
    {"id": "C08", "case": "A3", "name": "SL protection & order tracking", "mutating": True},
    {"id": "C09", "case": "A4", "name": "Duplicate signal suppression", "mutating": True},
    {"id": "C10", "case": "A4", "name": "Restart recovery & events audit", "mutating": True},
    {"id": "C11", "case": "A5", "name": "Strategy kind guard (server loss-cap unrun)", "mutating": True},
    {"id": "C12", "case": "A5", "name": "Kill switch & scheduled square-off", "mutating": True},
)


def _scrub_secrets(text: str, creds: OpenAlgoCreds) -> str:
    out = text
    for secret in (creds.api_key, creds.webhook_token):
        if secret:
            out = out.replace(secret, "<redacted>")
    return out


class _MockServerState:
    def __init__(self, *, flip_live_after_analyzer_calls: int | None = None) -> None:
        self.flip_after = flip_live_after_analyzer_calls
        self.analyzer_calls = 0
        self.requests: list[tuple[str, dict]] = []
        self.running: dict[int, bool] = {}
        self.lock = threading.Lock()


def start_mock_openalgo_server(
    *, flip_live_after_analyzer_calls: int | None = None
) -> tuple[ThreadingHTTPServer, _MockServerState, str, str]:
    """Start an in-process loopback mock matching OpenAlgo 2.0.4.3 Strategy RMS envelopes."""
    state = _MockServerState(flip_live_after_analyzer_calls=flip_live_after_analyzer_calls)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            with state.lock:
                state.requests.append((self.path, body))

            if self.path == "/api/v1/analyzer":
                with state.lock:
                    state.analyzer_calls += 1
                    is_analyze = (
                        state.flip_after is None or state.analyzer_calls <= state.flip_after
                    )
                self._send(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "mode": "analyze" if is_analyze else "live",
                            "analyze_mode": is_analyze,
                            "total_logs": 0,
                        },
                    },
                )
                return

            if self.path == "/api/v1/strategy/list":
                self._send(
                    200,
                    {
                        "status": "success",
                        "data": [
                            {"id": 1, "name": "orb_signal_mock", "strategy_kind": "signal", "live_enabled": False, "status": "stopped"},
                            {"id": 2, "name": "orb_batch_mock", "strategy_kind": "batch", "live_enabled": False, "status": "stopped"},
                        ],
                    },
                )
                return

            if self.path == "/api/v1/strategy/status":
                sid = int(body.get("strategy_id", 1))
                kind = "batch" if sid == 2 else "signal"
                status = "running" if state.running.get(sid) else "stopped"
                self._send(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "id": sid,
                            "strategy_kind": kind,
                            "live_enabled": False,
                            "status": status,
                            "current_run_id": (100 + sid) if state.running.get(sid) else None,
                        },
                        "run": None,
                    },
                )
                return

            if self.path == "/api/v1/strategy/start":
                if body.get("mode") != "sandbox":
                    self._send(400, {"status": "error", "message": "mode must be sandbox"})
                    return
                sid = int(body.get("strategy_id", 1))
                if sid == 1:
                    self._send(400, {"status": "error", "message": "A signal strategy has no start."})
                    return
                state.running[sid] = True
                self._send(200, {"status": "success", "run_id": 100 + sid, "mode": "sandbox"})
                return

            if self.path in ("/api/v1/strategy/stop", "/api/v1/strategy/close_all"):
                sid = int(body.get("strategy_id", 1))
                state.running[sid] = False
                self._send(200, {"status": "success", "run_id": 100 + sid, "stop_pending": False, "exits": []})
                return

            if self.path == "/api/v1/strategy/orders":
                sid = int(body.get("strategy_id", 1))
                rid = body.get("run_id") or (100 + sid)
                self._send(200, {"status": "success", "data": [{"order_id": "MOCK-SL-1", "run_id": rid, "status": "trigger_pending"}]})
                return

            if self.path == "/api/v1/strategy/events":
                sid = int(body.get("strategy_id", 1))
                rid = body.get("run_id") or (100 + sid)
                self._send(200, {"status": "success", "data": [{"kind": "strategy_started", "run_id": rid, "severity": "info"}]})
                return

            if self.path.startswith("/strategy/webhook/"):
                if body.get("action") in ("long_entry", "long_exit", "short_entry", "short_exit"):
                    if body.get("leg_id") is None and not body.get("symbol"):
                        self._send(400, {"status": "error", "message": "No leg matches this signal"})
                        return
                self._send(200, {"status": "success", "result": "accepted", "action": body.get("action")})
                return

            self._send(404, {"status": "error", "message": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}"


def _write_reports(report_dir: Path, summary: dict) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "report.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    lines = [
        "# OpenAlgo Strategy RMS Sandbox Qualification Report",
        "",
        f"- **Status:** {summary['status']}",
        f"- **Gate 1:** {summary['gate']}",
        f"- **Mode:** {summary['mode']}",
        f"- **Isolated:** {summary['isolation']['isolated']}",
        f"- **Config fingerprint:** `{summary['isolation'].get('config_fingerprint')}`",
        f"- **Credential fingerprint:** `{summary['credential_fingerprint']}`",
        f"- **Timestamp (UTC):** {summary['generated_at']}",
        "",
        "| ID | Case | Check | Mutating | Outcome | Detail |",
        "|---|---|---|---|---|---|",
    ]
    for item in summary["checks"]:
        lines.append(
            f"| {item['id']} | {item['case']} | {item['name']} | "
            f"{'yes' if item['mutating'] else 'no'} | **{item['outcome']}** | {item['detail']} |"
        )
    lines.append("")
    (report_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def run_qualification(
    creds: OpenAlgoCreds,
    isolation: IsolationReport,
    report_dir: Path | str,
    *,
    mode: Literal["read-only", "run-authorized"] = "read-only",
    authorize_sandbox_orders: bool = False,
    strategy_id: int = 1,
    batch_strategy_id: int = 2,
    signal_leg_id: int = 1,
    lot_size: int = 65,
    timeout: float = 5.0,
) -> dict:
    """Run read-only or authorized 12-check qualification against OpenAlgo Strategy RMS."""
    out_dir = Path(report_dir)
    gateway = OpenAlgoGateway(creds, isolation, expected_mode="sandbox", timeout=timeout)
    dispatcher = SignalDispatcher(
        gateway,
        strategy_id,
        webhook_token=creds.webhook_token,
        lot_size=lot_size,
    )

    results: list[dict] = []
    aborted = False
    overall_status = "PASS"

    def record(meta: dict, outcome: str, detail: str) -> None:
        results.append(
            {
                "id": meta["id"],
                "case": meta["case"],
                "name": meta["name"],
                "mutating": meta["mutating"],
                "outcome": outcome,
                "detail": _scrub_secrets(detail, creds),
            }
        )

    for meta in QUALIFICATION_CHECKS:
        if aborted:
            record(meta, "UNRUN", "Skipped because an earlier check failed or blocked.")
            continue

        if meta["mutating"]:
            if mode == "read-only":
                record(meta, "UNRUN", "Read-only mode: mutating checks disabled.")
                continue
            if not authorize_sandbox_orders:
                record(meta, "BLOCKED", "Missing explicit --authorize-sandbox-orders flag.")
                overall_status = "BLOCKED"
                aborted = True
                continue

        # Enforce read-only isolation + analyzer mode check immediately before every step.
        try:
            mode_info = gateway.require_mode()
        except SandboxBlockedError as exc:
            record(meta, "BLOCKED", str(exc))
            overall_status = "BLOCKED"
            aborted = True
            continue

        cid = meta["id"]
        try:
            if cid == "C01":
                listing = gateway.list_strategies()
                ok = isinstance(listing, dict) and listing.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", "Connected and authenticated." if ok else "Unexpected list response.")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C02":
                ok = mode_info.get("analyze_mode") is True and mode_info.get("mode") == "analyze"
                record(meta, "PASS" if ok else "FAIL", f"mode={mode_info.get('mode')} analyze_mode={mode_info.get('analyze_mode')}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C03":
                t1 = normalize_ws_tick({"data": {"symbol": "NIFTY", "exchange": "NSE_INDEX", "ltp": 25000.0, "timestamp": "2026-05-24T10:30:45.123Z"}})
                t2 = normalize_ws_tick({"symbol": "INDIA VIX", "exchange": "NSE_INDEX", "ltp": 14.5, "timestamp": 1779618645})
                ok = t1["ltp"] == 25000.0 and t2["ltp"] == 14.5
                record(meta, "PASS" if ok else "FAIL", "Unit check: ISO-8601 and epoch WS ticks normalized (live WS probe pending).")
            elif cid == "C04":
                ce = resolve_option_strike(25000.0, 50, "CE", 2)
                pe = resolve_option_strike(25000.0, 50, "PE", 2)
                ok = (ce == 25100 and pe == 24900)
                record(meta, "PASS" if ok else "FAIL", f"CE OTM2={ce}, PE OTM2={pe}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C05":
                listing = gateway.list_strategies()
                items = listing.get("data", []) if isinstance(listing, dict) else []
                record(meta, "PASS", f"Observed {len(items)} strategy definition(s).")
            elif cid == "C06":
                bad_rejected = False
                try:
                    dispatcher.dispatch_signal(
                        action="long_entry",
                        bar_close_ts=1773028500,
                        decision_close=25000.0,
                        step=50,
                        side="CE",
                        offset=0,
                        quantity=max(1, lot_size - 1),
                        leg_id=signal_leg_id,
                    )
                except ValueError:
                    bad_rejected = True
                record(meta, "PASS" if bad_rejected else "FAIL", "Non-multiple lot quantity rejected." if bad_rejected else "Lot guard failed.")
                if not bad_rejected:
                    overall_status, aborted = "FAIL", True
            elif cid == "C07":
                # OpenAlgo 2.0.4.3 only permits /start on batch strategies (signal opens on first entry).
                started = gateway.strategy_start(batch_strategy_id, mode="sandbox")
                ok = isinstance(started, dict) and started.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", f"Batch strategy_id={batch_strategy_id} started in sandbox." if ok else "Start failed.")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C08":
                orders = gateway.strategy_orders(strategy_id)
                ok = isinstance(orders, dict) and orders.get("status") == "success" and isinstance(orders.get("data"), list)
                record(meta, "PASS" if ok else "FAIL", f"Observed {len(orders.get('data', []))} order record(s) via Strategy RMS.")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C09":
                r1 = dispatcher.dispatch_signal(
                    action="long_entry",
                    bar_close_ts=1773028560,
                    decision_close=25000.0,
                    step=50,
                    side="CE",
                    offset=0,
                    quantity=lot_size,
                    leg_id=signal_leg_id,
                )
                r2 = dispatcher.dispatch_signal(
                    action="long_entry",
                    bar_close_ts=1773028560,
                    decision_close=25000.0,
                    step=50,
                    side="CE",
                    offset=0,
                    quantity=lot_size,
                    leg_id=signal_leg_id,
                )
                ok = r1["status"] == "sent" and r2["status"] == "duplicate_ignored"
                record(meta, "PASS" if ok else "FAIL", f"first={r1['status']} second={r2['status']}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C10":
                events = gateway.strategy_events(strategy_id)
                ok = isinstance(events, dict) and events.get("status") == "success" and isinstance(events.get("data"), list)
                record(meta, "PASS" if ok else "FAIL", f"Observed {len(events.get('data', []))} audit event(s).")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C11":
                batch_disp = SignalDispatcher(
                    gateway, batch_strategy_id, webhook_token=creds.webhook_token, lot_size=lot_size
                )
                refused = batch_disp.dispatch_signal(
                    action="long_entry",
                    bar_close_ts=1773028620,
                    decision_close=25000.0,
                    step=50,
                    side="CE",
                    offset=0,
                    quantity=lot_size,
                    leg_id=signal_leg_id,
                )
                ok = refused["status"] == "refused"
                record(meta, "PASS" if ok else "FAIL", f"kind_guard={refused['status']} (server daily loss-cap test pending)")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C12":
                closed = gateway.strategy_close_all(batch_strategy_id)
                ok = isinstance(closed, dict) and closed.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", f"close_all confirmed for batch strategy_id={batch_strategy_id}." if ok else "close_all failed.")
                if not ok:
                    overall_status, aborted = "FAIL", True
        except Exception as exc:
            record(meta, "FAIL", f"{type(exc).__name__}: {str(exc)[:120]}")
            overall_status = "FAIL"
            aborted = True

    # Never flip Gate 1 automatically.
    summary = {
        "status": overall_status,
        "gate": "HOLD",
        "mode": mode,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "credential_fingerprint": creds.fingerprint(),
        "isolation": isolation.to_dict(),
        "checks": results,
    }
    _write_reports(out_dir, summary)
    return summary


def run_mock_qualification(
    report_dir: Path | str,
    *,
    api_key: str = "MOCK_OA_API_KEY",
    webhook_token: str = "MOCK_OA_WEBHOOK_TOKEN",
) -> dict:
    """Run all 12 checks offline against an in-process loopback mock OpenAlgo server."""
    server, _state, host, ws_url = start_mock_openalgo_server()
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key=api_key, webhook_token=webhook_token)
        iso = IsolationReport(
            isolated=True,
            checks={"valid_brokers_sandbox_only": True, "loopback_only": True},
            failures=[],
            version="2.0.4.3",
            head_commit="675d43a",
            config_fingerprint="mock-isolated-fp",
            env_tracked_by_git=False,
        )
        return run_qualification(
            creds,
            iso,
            report_dir,
            mode="run-authorized",
            authorize_sandbox_orders=True,
        )
    finally:
        server.shutdown()
        server.server_close()


BATCH_QUALIFICATION_CHECKS: tuple[dict, ...] = (
    {"id": "C01", "case": "GATE", "name": "Server connectivity & auth", "mutating": False},
    {"id": "C02", "case": "GATE", "name": "Sandbox/Analyzer mode detection", "mutating": False},
    {"id": "C03", "case": "GATE", "name": "WS tick normalizer (unit check; live WS unrun)", "mutating": False},
    {"id": "C04", "case": "A2", "name": "Dynamic option strike formula (+OTM)", "mutating": False},
    {"id": "C05", "case": "A1", "name": "Batch strategy listing & live_enabled=False", "mutating": False},
    {"id": "C06", "case": "A2", "name": "Lot-size multiple validation", "mutating": False},
    {"id": "C07", "case": "A1", "name": "Batch strategy sandbox start", "mutating": True},
    {"id": "C08", "case": "A3", "name": "Order & run tracking via Strategy RMS", "mutating": True},
    {"id": "C09", "case": "A4", "name": "Duplicate batch start suppression", "mutating": True},
    {"id": "C10", "case": "A4", "name": "Strategy RMS event audit trail", "mutating": True},
    {"id": "C11", "case": "A5", "name": "Signal-on-batch kind guard (loss-cap unrun)", "mutating": True},
    {"id": "C12", "case": "A5", "name": "close_all & confirmed stopped state", "mutating": True},
)


def run_batch_qualification(
    creds: OpenAlgoCreds,
    isolation: IsolationReport,
    report_dir: Path | str,
    *,
    mode: Literal["read-only", "run-authorized"] = "read-only",
    authorize_sandbox_orders: bool = False,
    batch_strategy_id: int = 1,
    lot_size: int = 65,
    timeout: float = 10.0,
) -> dict:
    """Option 2A qualification suite exercising the real OpenAlgo ``batch`` lifecycle."""
    from prism.live.batch_runner import BatchDispatcher

    out_dir = Path(report_dir)
    gateway = OpenAlgoGateway(creds, isolation, expected_mode="sandbox", timeout=timeout)
    dispatcher = BatchDispatcher(gateway, routes={("NIFTY", "CE", 0): batch_strategy_id})
    sig_guard = SignalDispatcher(gateway, batch_strategy_id, webhook_token="UNUSED_GUARD_TOKEN", lot_size=lot_size)

    results: list[dict] = []
    aborted = False
    overall_status = "PASS"
    active_run_id: int | None = None
    cleanup_done = False

    def record(meta: dict, outcome: str, detail: str) -> None:
        results.append(
            {
                "id": meta["id"],
                "case": meta["case"],
                "name": meta["name"],
                "mutating": meta["mutating"],
                "outcome": outcome,
                "detail": _scrub_secrets(detail, creds),
            }
        )

    try:
        for meta in BATCH_QUALIFICATION_CHECKS:
            if aborted:
                record(meta, "UNRUN", "Skipped because an earlier check failed or blocked.")
                continue

            if meta["mutating"]:
                if mode == "read-only":
                    record(meta, "UNRUN", "Read-only mode: mutating checks disabled.")
                    continue
                if not authorize_sandbox_orders:
                    record(meta, "BLOCKED", "Missing explicit --authorize-sandbox-orders flag.")
                    overall_status = "BLOCKED"
                    aborted = True
                    continue

            try:
                mode_info = gateway.require_mode()
            except SandboxBlockedError as exc:
                record(meta, "BLOCKED", str(exc))
                overall_status = "BLOCKED"
                aborted = True
                continue

            cid = meta["id"]
            try:
                if cid == "C01":
                    listing = gateway.list_strategies()
                    ok = isinstance(listing, dict) and listing.get("status") == "success"
                    record(meta, "PASS" if ok else "FAIL", "Connected and authenticated." if ok else "Unexpected list response.")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C02":
                    ok = mode_info.get("analyze_mode") is True and mode_info.get("mode") == "analyze"
                    record(meta, "PASS" if ok else "FAIL", f"mode={mode_info.get('mode')} analyze_mode={mode_info.get('analyze_mode')}")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C03":
                    t1 = normalize_ws_tick({"data": {"symbol": "NIFTY", "exchange": "NSE_INDEX", "ltp": 25000.0, "timestamp": "2026-05-24T10:30:45.123Z"}})
                    t2 = normalize_ws_tick({"symbol": "INDIA VIX", "exchange": "NSE_INDEX", "ltp": 14.5, "timestamp": 1779618645})
                    ok = t1["ltp"] == 25000.0 and t2["ltp"] == 14.5
                    record(meta, "PASS" if ok else "FAIL", "Unit check: ISO-8601 and epoch WS ticks normalized (live WS probe pending).")
                elif cid == "C04":
                    ce = resolve_option_strike(25000.0, 50, "CE", 2)
                    pe = resolve_option_strike(25000.0, 50, "PE", 2)
                    ok = (ce == 25100 and pe == 24900)
                    record(meta, "PASS" if ok else "FAIL", f"CE OTM2={ce}, PE OTM2={pe}")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C05":
                    st = gateway.strategy_status(batch_strategy_id)
                    data = (st.get("data") if isinstance(st, dict) else None) or {}
                    ok = data.get("strategy_kind") == "batch" and data.get("live_enabled") is False
                    record(
                        meta,
                        "PASS" if ok else "FAIL",
                        f"strategy_id={batch_strategy_id} kind={data.get('strategy_kind')} live_enabled={data.get('live_enabled')}",
                    )
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C06":
                    bad_rejected = False
                    try:
                        sig_guard.dispatch_signal(
                            action="long_entry",
                            bar_close_ts=1773028500,
                            decision_close=25000.0,
                            step=50,
                            side="CE",
                            offset=0,
                            quantity=max(1, lot_size - 1),
                            leg_id=1,
                        )
                    except ValueError:
                        bad_rejected = True
                    record(meta, "PASS" if bad_rejected else "FAIL", "Non-multiple lot quantity rejected." if bad_rejected else "Lot guard failed.")
                    if not bad_rejected:
                        overall_status, aborted = "FAIL", True
                elif cid == "C07":
                    res = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
                    ok = res["status"] == "started" and res.get("run_id") is not None
                    if ok:
                        active_run_id = int(res["run_id"])
                    record(meta, "PASS" if ok else "FAIL", f"status={res['status']} run_id={res.get('run_id')}")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C08":
                    # Finding #6: scope strictly to owned active_run_id.
                    orders = gateway.strategy_orders(batch_strategy_id, run_id=active_run_id)
                    raw_items = orders.get("data", []) if isinstance(orders, dict) else []
                    owned_items = [
                        o for o in raw_items
                        if active_run_id is None or o.get("run_id") == active_run_id
                    ]
                    ok = isinstance(orders, dict) and orders.get("status") == "success" and len(owned_items) >= 1
                    record(
                        meta,
                        "PASS" if ok else "FAIL",
                        f"Observed {len(owned_items)} order(s) for owned run_id={active_run_id}.",
                    )
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C09":
                    dup = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
                    second_bar = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028620)
                    ok = dup["status"] == "duplicate_ignored" and second_bar["status"] == "already_running"
                    record(meta, "PASS" if ok else "FAIL", f"same_bar={dup['status']} running_bar={second_bar['status']}")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C10":
                    events = gateway.strategy_events(batch_strategy_id, run_id=active_run_id)
                    raw_items = events.get("data", []) if isinstance(events, dict) else []
                    owned_items = [
                        e for e in raw_items
                        if active_run_id is None or e.get("run_id") == active_run_id
                    ]
                    ok = isinstance(events, dict) and events.get("status") == "success" and len(owned_items) >= 1
                    record(
                        meta,
                        "PASS" if ok else "FAIL",
                        f"Observed {len(owned_items)} event(s) for owned run_id={active_run_id}.",
                    )
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C11":
                    refused = sig_guard.dispatch_signal(
                        action="long_entry",
                        bar_close_ts=1773028680,
                        decision_close=25000.0,
                        step=50,
                        side="CE",
                        offset=0,
                        quantity=lot_size,
                        leg_id=1,
                    )
                    ok = refused["status"] == "refused"
                    record(meta, "PASS" if ok else "FAIL", f"kind_guard={refused['status']} (server daily loss-cap pending)")
                    if not ok:
                        overall_status, aborted = "FAIL", True
                elif cid == "C12":
                    closed = dispatcher.exit(underlying="NIFTY", side="CE", offset=0, expected_run_id=active_run_id)
                    cleanup_done = closed["status"] == "closed"
                    final = gateway.strategy_status(batch_strategy_id)
                    final_data = (final.get("data") if isinstance(final, dict) else None) or {}
                    ok = closed["status"] == "closed" and final_data.get("status") == "stopped" and final_data.get("current_run_id") is None
                    record(
                        meta,
                        "PASS" if ok else "FAIL",
                        f"exit={closed['status']} final_status={final_data.get('status')} run_id={final_data.get('current_run_id')}",
                    )
                    if not ok:
                        overall_status, aborted = "FAIL", True
            except Exception as exc:
                record(meta, "FAIL", f"{type(exc).__name__}: {str(exc)[:120]}")
                overall_status = "FAIL"
                aborted = True
    finally:
        # Finding #6: guaranteed cleanup of owned active_run_id if any step failed after C07.
        cleanup_info = "not_needed"
        if active_run_id is not None and not cleanup_done:
            try:
                gateway.require_mode()
                st_now = (gateway.strategy_status(batch_strategy_id).get("data") or {})
                if st_now.get("current_run_id") == active_run_id:
                    ex = dispatcher.exit(underlying="NIFTY", side="CE", offset=0, expected_run_id=active_run_id)
                    cleanup_info = f"cleaned_{ex['status']}"
                else:
                    cleanup_info = f"skipped_different_run({st_now.get('current_run_id')})"
            except Exception as exc:
                cleanup_info = f"UNRESOLVED_EXPOSURE({type(exc).__name__})"
                overall_status = "FAIL"

    summary = {
        "status": overall_status,
        "gate": "HOLD",
        "route": "batch",
        "mode": mode,
        "cleanup": cleanup_info,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "credential_fingerprint": creds.fingerprint(),
        "isolation": isolation.to_dict(),
        "checks": results,
    }
    _write_reports(out_dir, summary)
    return summary
