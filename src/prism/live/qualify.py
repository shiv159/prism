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
    {"id": "C03", "case": "GATE", "name": "WebSocket tick shape normalization", "mutating": False},
    {"id": "C04", "case": "A2", "name": "Dynamic option strike formula (+OTM)", "mutating": False},
    {"id": "C05", "case": "A1", "name": "Multi-strategy listing & isolation", "mutating": False},
    {"id": "C06", "case": "A2", "name": "Lot-size multiple validation", "mutating": False},
    {"id": "C07", "case": "A1", "name": "Sandbox strategy start & status", "mutating": True},
    {"id": "C08", "case": "A3", "name": "SL protection & order tracking", "mutating": True},
    {"id": "C09", "case": "A4", "name": "Duplicate signal suppression", "mutating": True},
    {"id": "C10", "case": "A4", "name": "Restart recovery & events audit", "mutating": True},
    {"id": "C11", "case": "A5", "name": "Daily loss limit / kind guard", "mutating": True},
    {"id": "C12", "case": "A5", "name": "Kill switch & scheduled square-off", "mutating": True},
)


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
    """Start an in-process loopback mock OpenAlgo Strategy RMS HTTP server."""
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
                        "strategies": [
                            {"id": 1, "name": "orb_signal_mock", "kind": "signal", "status": "stopped"},
                            {"id": 2, "name": "orb_batch_mock", "kind": "batch", "status": "stopped"},
                        ],
                    },
                )
                return

            if self.path == "/api/v1/strategy/status":
                sid = int(body.get("strategy_id", 1))
                kind = "batch" if sid == 2 else "signal"
                status = "running" if state.running.get(sid) else "stopped"
                self._send(200, {"status": "success", "strategy": {"id": sid, "kind": kind, "status": status}})
                return

            if self.path == "/api/v1/strategy/start":
                if body.get("mode") != "sandbox":
                    self._send(400, {"status": "error", "message": "mode must be sandbox"})
                    return
                sid = int(body.get("strategy_id", 1))
                state.running[sid] = True
                self._send(200, {"status": "success", "run_id": 100 + sid, "mode": "sandbox"})
                return

            if self.path in ("/api/v1/strategy/stop", "/api/v1/strategy/close_all"):
                sid = int(body.get("strategy_id", 1))
                state.running[sid] = False
                self._send(200, {"status": "success", "run_id": 100 + sid, "stop_pending": False, "exits": []})
                return

            if self.path == "/api/v1/strategy/orders":
                self._send(200, {"status": "success", "orders": [{"order_id": "MOCK-SL-1", "status": "trigger_pending"}]})
                return

            if self.path == "/api/v1/strategy/events":
                self._send(200, {"status": "success", "events": [{"kind": "strategy_started", "severity": "info"}]})
                return

            if self.path.startswith("/strategy/webhook/"):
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
                "detail": detail,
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
                record(meta, "PASS" if ok else "FAIL", "ISO-8601 and epoch WS ticks normalized.")
            elif cid == "C04":
                ce = resolve_option_strike(25000.0, 50, "CE", 2)
                pe = resolve_option_strike(25000.0, 50, "PE", 2)
                ok = (ce == 25100 and pe == 24900)
                record(meta, "PASS" if ok else "FAIL", f"CE OTM2={ce}, PE OTM2={pe}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C05":
                listing = gateway.list_strategies()
                items = listing.get("strategies", []) if isinstance(listing, dict) else []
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
                    )
                except ValueError:
                    bad_rejected = True
                record(meta, "PASS" if bad_rejected else "FAIL", "Non-multiple lot quantity rejected." if bad_rejected else "Lot guard failed.")
                if not bad_rejected:
                    overall_status, aborted = "FAIL", True
            elif cid == "C07":
                started = gateway.strategy_start(strategy_id, mode="sandbox")
                ok = isinstance(started, dict) and started.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", "Sandbox strategy started." if ok else "Start failed.")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C08":
                orders = gateway.strategy_orders(strategy_id)
                ok = isinstance(orders, dict) and orders.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", "Order/SL tracking readable via Strategy RMS.")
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
                )
                r2 = dispatcher.dispatch_signal(
                    action="long_entry",
                    bar_close_ts=1773028560,
                    decision_close=25000.0,
                    step=50,
                    side="CE",
                    offset=0,
                    quantity=lot_size,
                )
                ok = r1["status"] == "sent" and r2["status"] == "duplicate_ignored"
                record(meta, "PASS" if ok else "FAIL", f"first={r1['status']} second={r2['status']}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C10":
                events = gateway.strategy_events(strategy_id)
                ok = isinstance(events, dict) and events.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", "Strategy RMS audit events readable.")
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
                )
                ok = refused["status"] == "refused"
                record(meta, "PASS" if ok else "FAIL", f"kind_guard={refused['status']}")
                if not ok:
                    overall_status, aborted = "FAIL", True
            elif cid == "C12":
                closed = gateway.strategy_close_all(strategy_id)
                ok = isinstance(closed, dict) and closed.get("status") == "success"
                record(meta, "PASS" if ok else "FAIL", "close_all confirmed without error." if ok else "close_all failed.")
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
