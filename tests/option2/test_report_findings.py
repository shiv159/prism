"""Regression tests for findings #1-#6 in docs/superpowers/plans/2026-12-21-option-b-lite.md."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pandas as pd
import pytest

from prism.backtest.runner import run_spot_backtest
from prism.credentials import OpenAlgoCreds
from prism.data.rebuild_options import rebuild_contract
from prism.live.batch_runner import BatchDispatcher, StrategyBinding
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway
from prism.live.qualify import run_batch_qualification

IST = timezone(timedelta(hours=5, minutes=30))


def _iso() -> IsolationReport:
    return IsolationReport(
        isolated=True,
        checks={"valid_brokers_sandbox_only": True},
        failures=[],
        version="2.0.4.3",
        head_commit="675d43a",
        config_fingerprint="report-fix-fp",
        env_tracked_by_git=False,
    )


def _spot_session(closes: list[float]) -> pd.DataFrame:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        rows.append(
            {
                "ts": base + i * 60,
                "open": prev,
                "high": max(prev, c) + 2.0,
                "low": min(prev, c) - 2.0,
                "close": c,
                "volume": 100.0,
            }
        )
        prev = c
    return pd.DataFrame(rows)


def _options_for(
    spot_df: pd.DataFrame,
    strike: float,
    side: str,
    *,
    underlying: str = "NIFTY",
    expiry: str = "2026-03-12",
    price: float = 100.0,
    drop_indices: set[int] | None = None,
) -> pd.DataFrame:
    rows = []
    for i, row in spot_df.iterrows():
        if drop_indices and i in drop_indices:
            continue
        p = price + i * 0.5
        rows.append(
            {
                "ts": int(row["ts"]),
                "underlying": underlying,
                "expiry": expiry,
                "open": p,
                "high": p + 2.0,
                "low": max(0.05, p - 2.0),
                "close": p,
                "volume": 50.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "REAL",
                "estimated": False,
            }
        )
    return pd.DataFrame(rows)


# --- Finding #1: Causal next-bar entry + premium reservation ---

def test_f1_rejects_entry_exceeding_capital_and_fills_next_bar() -> None:
    closes = [25000.0] * 15 + [25020.0, 25025.0, 25030.0, 25040.0, 25050.0, 25060.0, 25055.0, 25050.0, 25045.0, 25040.0]
    spot = _spot_session(closes)
    # Breakout signal fires at index 15 (close 25020 -> strike 25000 CE).
    opts = _options_for(spot, 25000.0, "CE", price=100.0)

    # Capital 100 cannot buy 65 * 108 = 7,020!
    poor = run_spot_backtest(
        spot, opts, capital=100.0, lots=1, lot_size=65, rr=2.0,
        exit_at="09:39", square_off_cutoff="15:10", range_minutes=15,
        underlying="NIFTY", expiry="2026-03-12",
    )
    assert len(poor.all_trades) == 0
    assert len(poor.rejected_signals) >= 1
    assert poor.rejected_signals[0]["reason"] == "insufficient_capital"

    # Adequate capital fills STRICTLY AFTER decision bar (index >= 16, NOT index 15!).
    rich = run_spot_backtest(
        spot, opts, capital=100000.0, lots=1, lot_size=65, rr=2.0,
        exit_at="09:39", square_off_cutoff="15:10", range_minutes=15,
        underlying="NIFTY", expiry="2026-03-12",
    )
    assert len(rich.all_trades) == 1
    decision_ts = int(spot.loc[15, "ts"])
    assert rich.all_trades[0]["entry_ts"] > decision_ts


# --- Finding #2: Pending exits, unresolved positions, None coverage, metrics.analyse ---

def test_f2_missing_exit_marks_unresolved_none_coverage_and_valid_trade_has_performance() -> None:
    closes = [25000.0] * 15 + [25020.0, 25025.0, 25030.0, 25040.0, 25050.0, 25060.0, 25055.0, 25050.0, 25045.0, 25040.0]
    spot = _spot_session(closes)
    # Remove the last bar (scheduled exit 09:39 = index 24) -> unresolved exposure!
    opts_missing_exit = _options_for(spot, 25000.0, "CE", drop_indices={24})
    res_inc = run_spot_backtest(
        spot, opts_missing_exit, capital=100000.0, lots=1, lot_size=65, rr=2.0,
        exit_at="09:39", square_off_cutoff="15:10", range_minutes=15,
        underlying="NIFTY", expiry="2026-03-12",
    )
    assert len(res_inc.all_trades) == 0
    assert len(res_inc.unresolved_positions) == 1
    assert res_inc.session_incomplete is True
    assert res_inc.real_coverage_pct is None
    assert res_inc.low_coverage is True

    # Valid complete trade MUST produce real non-None metrics.analyse performance!
    opts_full = _options_for(spot, 25000.0, "CE")
    res_ok = run_spot_backtest(
        spot, opts_full, capital=100000.0, lots=1, lot_size=65, rr=2.0,
        exit_at="09:39", square_off_cutoff="15:10", range_minutes=15,
        underlying="NIFTY", expiry="2026-03-12",
    )
    assert len(res_ok.all_trades) == 1
    assert res_ok.performance is not None
    assert res_ok.real_coverage_pct == 100.0
    assert res_ok.session_incomplete is False


# --- Finding #3: Dated contract identity (expiry + underlying) ---

def test_f3_mixed_expiries_sharing_strike_stay_isolated() -> None:
    expiry_a = date(2026, 3, 12)
    expiry_b = date(2026, 3, 19)
    spot = _spot_session([25000.0] * 5)
    ts_list = spot["ts"].tolist()
    raw_a = pd.DataFrame(
        [{"ts": ts_list[0], "underlying": "NIFTY", "expiry": str(expiry_a), "strike": 25000.0, "opt_type": "CE", "rel_strike": 0, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 50.0, "spot": 25000.0, "iv": 15.0, "oi": 1000.0}]
    )
    raw_b = pd.DataFrame(
        [{"ts": ts_list[0], "underlying": "NIFTY", "expiry": str(expiry_b), "strike": 25000.0, "opt_type": "CE", "rel_strike": 0, "open": 250.0, "high": 251.0, "low": 249.0, "close": 250.0, "volume": 80.0, "spot": 25000.0, "iv": 18.0, "oi": 2000.0}]
    )
    alone = rebuild_contract(raw_a, spot, expiry_a, 25000.0, "CE", underlying="NIFTY")
    mixed = rebuild_contract(pd.concat([raw_b, raw_a], ignore_index=True), spot, expiry_a, 25000.0, "CE", underlying="NIFTY")
    pd.testing.assert_frame_equal(alone.reset_index(drop=True), mixed.reset_index(drop=True), check_exact=True)
    assert alone.iloc[0]["close"] == 100.0
    assert alone.iloc[0]["expiry"] == str(expiry_a)

    # Backtest runner refuses ambiguous multi-expiry options frame unless expiry/underlying specified!
    closes = [25000.0] * 15 + [25020.0] * 10
    sp2 = _spot_session(closes)
    opt_mixed = pd.concat(
        [
            _options_for(sp2, 25000.0, "CE", expiry="2026-03-12", price=100.0),
            _options_for(sp2, 25000.0, "CE", expiry="2026-03-19", price=250.0),
        ],
        ignore_index=True,
    )
    with pytest.raises(ValueError):
        run_spot_backtest(
            sp2, opt_mixed, capital=100000.0, lots=1, lot_size=65, rr=2.0,
            exit_at="09:39", square_off_cutoff="15:10", range_minutes=15,
        )


# --- Finding #4 & #5: Independent RMS ownership, atomic persistence, stop_pending ---

class _RichMockState:
    def __init__(self, *, stop_pending: bool = False, fail_after_start: bool = False) -> None:
        self.stop_pending = stop_pending
        self.fail_after_start = fail_after_start
        self.next_run = 10
        self.running: dict[int, int] = {}
        self.orders: list[dict] = [{"order_id": "OLD-ORDER", "run_id": 1, "status": "complete"}]
        self.events: list[dict] = [{"kind": "old_event", "run_id": 1, "severity": "info"}]
        self.starts: list[int] = []
        self.closes: list[int] = []
        self.lock = threading.Lock()


def _start_rich_mock(state: _RichMockState):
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
            sid = int(body.get("strategy_id", 1))
            if self.path == "/api/v1/analyzer":
                self._send(200, {"status": "success", "data": {"mode": "analyze", "analyze_mode": True, "total_logs": 0}})
                return
            if self.path == "/api/v1/strategy/list":
                self._send(200, {"status": "success", "data": [{"id": 1, "strategy_kind": "batch", "live_enabled": False}]})
                return
            if self.path == "/api/v1/strategy/status":
                rid = state.running.get(sid)
                self._send(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "id": sid,
                            "strategy_kind": "batch",
                            "live_enabled": False,
                            "status": "running" if rid is not None else "stopped",
                            "current_run_id": rid,
                        },
                        "run": {"id": rid} if rid is not None else None,
                    },
                )
                return
            if self.path == "/api/v1/strategy/start":
                with state.lock:
                    state.starts.append(sid)
                    rid = state.next_run
                    state.next_run += 1
                    state.running[sid] = rid
                    if not state.fail_after_start:
                        state.orders.append({"order_id": f"NEW-{rid}", "run_id": rid, "status": "complete"})
                        state.events.append({"kind": "run_started", "run_id": rid, "severity": "info"})
                self._send(200, {"status": "success", "run_id": rid, "mode": "sandbox", "legs": [{"symbol": "NIFTY22DEC2625000CE"}]})
                return
            if self.path == "/api/v1/strategy/close_all":
                with state.lock:
                    state.closes.append(sid)
                    rid = state.running.get(sid)
                    if not state.stop_pending:
                        state.running.pop(sid, None)
                self._send(200, {"status": "success", "run_id": rid, "stop_pending": state.stop_pending, "exits": []})
                return
            if self.path == "/api/v1/strategy/orders":
                want_run = body.get("run_id")
                items = [o for o in state.orders if want_run is None or o["run_id"] == want_run]
                self._send(200, {"status": "success", "data": items})
                return
            if self.path == "/api/v1/strategy/events":
                want_run = body.get("run_id")
                items = [e for e in state.events if want_run is None or e["run_id"] == want_run]
                self._send(200, {"status": "success", "data": items})
                return
            self._send(404, {"status": "error", "message": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}"


def test_f4_forbids_shared_rms_id_and_isolates_exits() -> None:
    b1 = StrategyBinding(prism_strategy_id="orb_a", rms_strategy_id=10, underlying="NIFTY", side="CE", offset=0, expiry="2026-12-22", quantity=65)
    b2 = StrategyBinding(prism_strategy_id="orb_b", rms_strategy_id=10, underlying="NIFTY", side="CE", offset=0, expiry="2026-12-22", quantity=65)
    state = _RichMockState()
    srv, host, ws = _start_rich_mock(state)
    try:
        gw = OpenAlgoGateway(OpenAlgoCreds(host=host, ws_url=ws, api_key="KEY"), _iso())
        with pytest.raises(ValueError):
            BatchDispatcher.from_bindings(gw, [b1, b2])

        b2_own = StrategyBinding(prism_strategy_id="orb_b", rms_strategy_id=11, underlying="NIFTY", side="CE", offset=0, expiry="2026-12-22", quantity=65)
        disp = BatchDispatcher.from_bindings(gw, [b1, b2_own])
        r1 = disp.enter_strategy("orb_a", bar_close_ts=1773028560)
        r2 = disp.enter_strategy("orb_b", bar_close_ts=1773028560)
        assert r1["run_id"] != r2["run_id"]
        # Closing orb_a leaves orb_b untouched!
        e1 = disp.exit_strategy("orb_a", expected_run_id=r1["run_id"])
        assert e1["status"] == "closed"
        assert 11 in state.running and 10 not in state.running
        # Stale run_id exit is refused!
        stale = disp.exit_strategy("orb_b", expected_run_id=r1["run_id"])
        assert stale["status"] == "refused"
    finally:
        srv.shutdown()
        srv.server_close()


def test_f5_persists_intents_across_restart_and_handles_stop_pending(tmp_path: Path) -> None:
    state_file = tmp_path / "batch_intents.json"
    state = _RichMockState(stop_pending=True)
    srv, host, ws = _start_rich_mock(state)
    try:
        gw = OpenAlgoGateway(OpenAlgoCreds(host=host, ws_url=ws, api_key="KEY"), _iso())
        b1 = StrategyBinding(prism_strategy_id="orb_a", rms_strategy_id=10, underlying="NIFTY", side="CE", offset=0, expiry="2026-12-22", quantity=65)

        d1 = BatchDispatcher.from_bindings(gw, [b1], state_path=state_file)
        r1 = d1.enter_strategy("orb_a", bar_close_ts=1773028560)
        assert r1["status"] == "started"

        # stop_pending=True MUST NOT report "closed"!
        ex = d1.exit_strategy("orb_a", expected_run_id=r1["run_id"])
        assert ex["status"] == "stop_pending"

        # Simulated process restart reloads state from disk and refuses duplicate start!
        d2 = BatchDispatcher.from_bindings(gw, [b1], state_path=state_file)
        dup = d2.enter_strategy("orb_a", bar_close_ts=1773028560)
        assert dup["status"] == "duplicate_ignored"
        assert len(state.starts) == 1
    finally:
        srv.shutdown()
        srv.server_close()


# --- Finding #6: Run-scoped C08/C10 and guaranteed cleanup on failure ---

def test_f6_qualify_checks_owned_run_only_and_cleans_up_on_error(tmp_path: Path) -> None:
    # Old run 1 has orders/events; new run 10 has NONE -> C08 MUST FAIL, AND cleanup MUST close run 10!
    state = _RichMockState(fail_after_start=True)
    srv, host, ws = _start_rich_mock(state)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws, api_key="KEY_F6")
        summary = run_batch_qualification(
            creds,
            _iso(),
            tmp_path / "qual-f6",
            mode="run-authorized",
            authorize_sandbox_orders=True,
            batch_strategy_id=10,
        )
        assert summary["status"] == "FAIL"
        by_id = {c["id"]: c for c in summary["checks"]}
        assert by_id["C08"]["outcome"] == "FAIL"
        # Despite failing at C08, cleanup MUST have closed the owned run 10!
        assert 10 in state.closes
        assert 10 not in state.running
    finally:
        srv.shutdown()
        srv.server_close()
