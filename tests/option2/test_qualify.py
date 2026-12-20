"""Tests for the OpenAlgo Strategy RMS qualification suite (Task 7)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prism.credentials import OpenAlgoCreds
from prism.live.isolation import IsolationReport
from prism.live.qualify import (
    QUALIFICATION_CHECKS,
    run_mock_qualification,
    run_qualification,
    start_mock_openalgo_server,
)


def _isolated_report() -> IsolationReport:
    return IsolationReport(
        isolated=True,
        checks={"valid_brokers_sandbox_only": True},
        failures=[],
        version="2.0.4.3",
        head_commit="675d43a",
        config_fingerprint="deadbeef1234",
        env_tracked_by_git=False,
    )


def test_mock_qualification_exercises_all_12_checks(tmp_path: Path) -> None:
    report_dir = tmp_path / "qual-mock"
    summary = run_mock_qualification(report_dir)
    assert len(QUALIFICATION_CHECKS) == 12
    assert len(summary["checks"]) == 12
    assert summary["gate"] == "HOLD"
    assert summary["status"] == "PASS"
    assert all(c["outcome"] == "PASS" for c in summary["checks"])
    assert (report_dir / "report.json").is_file()
    assert (report_dir / "report.md").is_file()


def test_aborts_mutating_checks_without_authorize_flag(tmp_path: Path) -> None:
    server, state, host, ws_url = start_mock_openalgo_server()
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_AUTH_CANARY", webhook_token="WH_AUTH_CANARY")
        summary = run_qualification(
            creds,
            _isolated_report(),
            tmp_path / "qual-unauth",
            mode="run-authorized",
            authorize_sandbox_orders=False,
        )
        assert summary["status"] == "BLOCKED"
        assert summary["gate"] == "HOLD"
        # No mutating strategy/webhook POSTs may be sent without explicit authorization.
        assert not any(
            p.startswith("/strategy/webhook/") or p.endswith("/start") or p.endswith("/close_all")
            for p, _ in state.requests
        )
    finally:
        server.shutdown()
        server.server_close()


def test_aborts_immediately_if_mode_flips_mid_run(tmp_path: Path) -> None:
    server, state, host, ws_url = start_mock_openalgo_server(flip_live_after_analyzer_calls=3)
    try:
        creds = OpenAlgoCreds(host=host, ws_url=ws_url, api_key="KEY_FLIP_CANARY", webhook_token="WH_FLIP_CANARY")
        summary = run_qualification(
            creds,
            _isolated_report(),
            tmp_path / "qual-flip",
            mode="run-authorized",
            authorize_sandbox_orders=True,
        )
        assert summary["status"] in ("FAIL", "BLOCKED")
        assert summary["gate"] == "HOLD"
        outcomes = [c["outcome"] for c in summary["checks"]]
        assert "FAIL" in outcomes or "BLOCKED" in outcomes
        assert "UNRUN" in outcomes
    finally:
        server.shutdown()
        server.server_close()


def test_report_redacts_api_key_and_webhook_token(tmp_path: Path) -> None:
    raw_key = "SUPER_SECRET_OA_API_KEY_987654321"
    raw_wh = "SUPER_SECRET_OA_WH_TOKEN_123456789"
    report_dir = tmp_path / "qual-redact"
    run_mock_qualification(report_dir, api_key=raw_key, webhook_token=raw_wh)

    for fname in ("report.json", "report.md"):
        content = (report_dir / fname).read_text(encoding="utf-8")
        assert raw_key not in content
        assert raw_wh not in content
