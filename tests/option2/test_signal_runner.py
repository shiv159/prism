"""Tests for OpenAlgoGateway (oa.py) and SignalDispatcher (signal_runner.py) (Task 6)."""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import pytest

from prism.credentials import OpenAlgoCreds
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError, normalize_ws_tick
from prism.live.signal_runner import SignalDispatcher

_SRC = Path(__file__).resolve().parents[2] / "src" / "prism"


def _isolated_report(*, isolated: bool = True) -> IsolationReport:
    return IsolationReport(
        isolated=isolated,
        checks={"valid_brokers_sandbox_only": isolated},
        failures=[] if isolated else ["VALID_BROKERS unsafe"],
        version="2.0.4.3",
        head_commit="675d43a",
        config_fingerprint="abc123def456",
        env_tracked_by_git=False,
    )


class _MockOpenAlgoState:
    def __init__(self) -> None:
        self.analyze_mode = True
        self.delay_analyzer = 0.0
        self.delay_webhook = 0.0
        self.webhook_status = 200
        self.strategy_kind: str | None = "signal"
        self.live_enabled = False
        self.requests: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def record(self, path: str, body: dict) -> None:
        with self.lock:
            self.requests.append((path, body))


def _start_mock_server(state: _MockOpenAlgoState):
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
            state.record(self.path, body)

            if self.path == "/api/v1/analyzer":
                if state.delay_analyzer > 0:
                    time.sleep(state.delay_analyzer)
                self._send(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "mode": "analyze" if state.analyze_mode else "live",
                            "analyze_mode": state.analyze_mode,
                            "total_logs": 0,
                        },
                    },
                )
                return

            if self.path == "/api/v1/strategy/status":
                # Exact OpenAlgo 2.0.4.3 envelope: {"status": "success", "data": {...}, "run": ...}
                data = {
                    "id": body.get("strategy_id", 1),
                    "live_enabled": state.live_enabled,
                    "status": "stopped",
                }
                if state.strategy_kind is not None:
                    data["strategy_kind"] = state.strategy_kind
                self._send(200, {"status": "success", "data": data, "run": None})
                return

            if self.path == "/api/v1/strategy/start":
                if body.get("mode") != "sandbox":
                    self._send(400, {"status": "error", "message": "mode required"})
                    return
                if state.strategy_kind == "signal":
                    self._send(400, {"status": "error", "message": "A signal strategy has no start."})
                    return
                self._send(200, {"status": "success", "run_id": 10, "mode": "sandbox"})
                return

            if self.path.startswith("/strategy/webhook/"):
                if state.delay_webhook > 0:
                    time.sleep(state.delay_webhook)
                if state.webhook_status >= 400:
                    self._send(state.webhook_status, {"status": "error", "message": "rejected"})
                    return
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
    return server, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}"


def test_no_analyzer_toggle_anywhere_in_oa_py() -> None:
    oa_path = _SRC / "live" / "oa.py"
    source = oa_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(oa_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and "toggle" in node.func.attr.lower():
                raise AssertionError(f"Forbidden toggle call in oa.py: {node.func.attr}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "analyzer/toggle" not in node.value.lower()
            assert "analyzertoggle" not in node.value.lower()


def test_blocks_dispatch_when_mode_flips_to_live_or_timeout() -> None:
    state = _MockOpenAlgoState()
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=0.3)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        # Mode flip to live -> blocked with zero webhook/strategy POSTs.
        state.analyze_mode = False
        with pytest.raises(SandboxBlockedError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028560,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
                leg_id=1,
            )
        assert not any("/strategy/" in p for p, _ in state.requests)

        # Timeout -> also fail closed.
        state.analyze_mode = True
        state.delay_analyzer = 0.6
        with pytest.raises(SandboxBlockedError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028620,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
                leg_id=1,
            )
        assert not any("/strategy/" in p for p, _ in state.requests)
    finally:
        server.shutdown()
        server.server_close()


def test_deduplicates_repeated_signal_for_same_bar_close() -> None:
    state = _MockOpenAlgoState()
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=2.0)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        first = dispatcher.dispatch_signal(
            action="long_entry",
            bar_close_ts=1773028560,
            decision_close=25000.0,
            step=50,
            side="CE",
            offset=1,
            quantity=65,
            leg_id=1,
        )
        second = dispatcher.dispatch_signal(
            action="long_entry",
            bar_close_ts=1773028560,
            decision_close=25000.0,
            step=50,
            side="CE",
            offset=1,
            quantity=65,
            leg_id=1,
        )
        assert first["status"] == "sent"
        assert second["status"] == "duplicate_ignored"
        webhook_calls = [r for r in state.requests if r[0].startswith("/strategy/webhook/")]
        assert len(webhook_calls) == 1
        assert webhook_calls[0][1]["strike"] == 25050
        assert webhook_calls[0][1]["leg_id"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_requires_leg_id_or_symbol_for_signal_action() -> None:
    state = _MockOpenAlgoState()
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=2.0)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        with pytest.raises(ValueError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028560,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
            )
    finally:
        server.shutdown()
        server.server_close()


def test_rejects_mismatched_signal_vs_batch_kind_and_missing_kind() -> None:
    state = _MockOpenAlgoState()
    state.strategy_kind = "batch"
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=2.0)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        res = dispatcher.dispatch_signal(
            action="long_entry",
            bar_close_ts=1773028560,
            decision_close=25000.0,
            step=50,
            side="CE",
            offset=0,
            quantity=65,
            leg_id=1,
        )
        assert res["status"] == "refused"
        assert "kind" in res["reason"].lower()

        # Missing strategy_kind must fail closed too.
        state.strategy_kind = None
        res_missing = dispatcher.dispatch_signal(
            action="long_entry",
            bar_close_ts=1773028620,
            decision_close=25000.0,
            step=50,
            side="CE",
            offset=0,
            quantity=65,
            leg_id=1,
        )
        assert res_missing["status"] == "refused"
        assert not any(p.startswith("/strategy/webhook/") for p, _ in state.requests)

        # live_enabled=True in sandbox mode must raise SandboxBlockedError.
        state.strategy_kind = "signal"
        state.live_enabled = True
        with pytest.raises(SandboxBlockedError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028680,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
                leg_id=1,
            )
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_token_redacted_on_http_error() -> None:
    state = _MockOpenAlgoState()
    state.webhook_status = 400
    secret_wh = "SUPER_SECRET_WH_TOKEN_XYZ_999"
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token=secret_wh)
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=2.0)
        with pytest.raises(RuntimeError) as exc_info:
            gw.send_webhook_signal(secret_wh, "long_entry", {"leg_id": 1, "exchange": "NFO", "product": "NRML"})
        assert secret_wh not in str(exc_info.value)
        assert "<redacted>" in str(exc_info.value)
    finally:
        server.shutdown()
        server.server_close()


def test_ambiguous_timeout_blocks_retry_duplicate() -> None:
    state = _MockOpenAlgoState()
    state.delay_webhook = 0.5
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=0.2)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        with pytest.raises(Exception):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028560,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
                leg_id=1,
            )

        # Retry for the exact same (strategy_id, bar_close_ts, action) must be blocked as duplicate/ambiguous.
        state.delay_webhook = 0.0
        retry = dispatcher.dispatch_signal(
            action="long_entry",
            bar_close_ts=1773028560,
            decision_close=25000.0,
            step=50,
            side="CE",
            offset=0,
            quantity=65,
            leg_id=1,
        )
        assert retry["status"] == "duplicate_ignored"
    finally:
        server.shutdown()
        server.server_close()


def test_rejects_bad_lot_multiple_and_cnc_on_fno() -> None:
    state = _MockOpenAlgoState()
    server, host, ws_url = _start_mock_server(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_CANARY", webhook_token="WH_CANARY")
        gw = OpenAlgoGateway(creds, _isolated_report(isolated=True), timeout=2.0)
        dispatcher = SignalDispatcher(gw, strategy_id=1, webhook_token="WH_CANARY", lot_size=65)

        with pytest.raises(ValueError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028560,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=50,
                leg_id=1,
            )
        with pytest.raises(ValueError):
            dispatcher.dispatch_signal(
                action="long_entry",
                bar_close_ts=1773028620,
                decision_close=25000.0,
                step=50,
                side="CE",
                offset=0,
                quantity=65,
                leg_id=1,
                product="CNC",
            )
    finally:
        server.shutdown()
        server.server_close()


def test_ws_tick_normalizer_accepts_iso_and_int_timestamps() -> None:
    iso_msg = {
        "data": {
            "symbol": "NIFTY",
            "exchange": "NSE_INDEX",
            "ltp": 25012.5,
            "timestamp": "2026-05-24T10:30:45.123Z",
        }
    }
    int_msg = {
        "symbol": "INDIA VIX",
        "exchange": "NSE_INDEX",
        "ltp": 14.25,
        "timestamp": 1779618645,
    }
    t1 = normalize_ws_tick(iso_msg)
    t2 = normalize_ws_tick(int_msg)
    assert t1["symbol"] == "NIFTY" and t1["ltp"] == 25012.5 and isinstance(t1["ts"], float)
    assert t2["symbol"] == "INDIA VIX" and t2["ltp"] == 14.25 and isinstance(t2["ts"], float)


def test_sole_openalgo_api_importer() -> None:
    for folder in (_SRC / "live", _SRC / "core", _SRC / "data", _SRC / "backtest"):
        if not folder.exists():
            continue
        for py_file in folder.rglob("*.py"):
            rel = py_file.relative_to(_SRC).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "openalgo.api" or alias.name.startswith("openalgo.api."):
                            assert rel == "live/oa.py", f"openalgo.api imported in {rel}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "openalgo.api" or node.module.startswith("openalgo.api."):
                        assert rel == "live/oa.py", f"openalgo.api imported in {rel}"
                    if node.module == "openalgo" and any(a.name == "api" for a in node.names):
                        assert rel == "live/oa.py", f"openalgo.api imported in {rel}"
