"""Tests for Option 2A BatchDispatcher (batch Strategy RMS for index options)."""

from __future__ import annotations

import pytest

from prism.credentials import OpenAlgoCreds
from prism.live.batch_runner import BatchDispatcher
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError
from prism.live.qualify import run_batch_qualification, start_mock_openalgo_server


def _iso() -> IsolationReport:
    return IsolationReport(
        isolated=True,
        checks={"valid_brokers_sandbox_only": True},
        failures=[],
        version="2.0.4.3",
        head_commit="675d43a",
        config_fingerprint="batch-test-fp",
        env_tracked_by_git=False,
    )


def test_batch_dispatcher_routes_start_dedupes_and_closes() -> None:
    server, state, host, ws_url = start_mock_openalgo_server()
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_BATCH_2A")
        gw = OpenAlgoGateway(creds, _iso(), timeout=2.0)
        dispatcher = BatchDispatcher(gw, routes={("NIFTY", "CE", 0): 2})

        r1 = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
        assert r1["status"] == "started"
        assert r1["strategy_id"] == 2
        assert r1["mode"] == "sandbox"

        # Duplicate for same bar_close_ts is ignored cleanly.
        r2 = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
        assert r2["status"] == "duplicate_ignored"

        # Different bar while already running refuses double-start.
        r3 = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028620)
        assert r3["status"] == "already_running"

        # Exit closes cleanly and second exit is a safe no-op.
        e1 = dispatcher.exit(underlying="NIFTY", side="CE", offset=0)
        assert e1["status"] == "closed"
        e2 = dispatcher.exit(underlying="NIFTY", side="CE", offset=0)
        assert e2["status"] == "already_stopped"

        starts = [b for p, b in state.requests if p == "/api/v1/strategy/start"]
        assert len(starts) == 1
        assert starts[0] == {"apikey": "KEY_BATCH_2A", "strategy_id": 2, "mode": "sandbox"}
    finally:
        server.shutdown()
        server.server_close()


def test_batch_dispatcher_refuses_signal_kind_and_unmapped_route() -> None:
    server, _state, host, ws_url = start_mock_openalgo_server()
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_BATCH_GUARD")
        gw = OpenAlgoGateway(creds, _iso(), timeout=2.0)
        dispatcher = BatchDispatcher(gw, routes={("NIFTY", "CE", 0): 1})  # id 1 is signal in mock

        res = dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
        assert res["status"] == "refused"
        assert "batch" in res["reason"].lower()

        with pytest.raises(KeyError):
            dispatcher.enter(underlying="BANKNIFTY", side="PE", offset=1, bar_close_ts=1773028560)
    finally:
        server.shutdown()
        server.server_close()


def test_batch_dispatcher_blocks_when_mode_flips_live() -> None:
    server, state, host, ws_url = start_mock_openalgo_server(flip_live_after_analyzer_calls=0)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_BATCH_LIVE")
        gw = OpenAlgoGateway(creds, _iso(), timeout=2.0)
        dispatcher = BatchDispatcher(gw, routes={("NIFTY", "CE", 0): 2})

        with pytest.raises(SandboxBlockedError):
            dispatcher.enter(underlying="NIFTY", side="CE", offset=0, bar_close_ts=1773028560)
        assert not any(p == "/api/v1/strategy/start" for p, _ in state.requests)
    finally:
        server.shutdown()
        server.server_close()


def test_run_batch_qualification_mock_passes_all_12_checks(tmp_path) -> None:
    server, _state, host, ws_url = start_mock_openalgo_server()
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_QUAL_2A")
        summary = run_batch_qualification(
            creds,
            _iso(),
            tmp_path / "qual-2a",
            mode="run-authorized",
            authorize_sandbox_orders=True,
            batch_strategy_id=2,
            lot_size=65,
        )
        assert summary["status"] == "PASS"
        assert summary["gate"] == "HOLD"
        assert summary["route"] == "batch"
        assert len(summary["checks"]) == 12
        assert all(c["outcome"] == "PASS" for c in summary["checks"])
    finally:
        server.shutdown()
        server.server_close()
