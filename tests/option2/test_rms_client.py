"""Tests for OpenAlgo Strategy RMS client validation, fill classification, and ownership safety."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

import httpx
import pytest

from prism.core.registry import StrategyDefinition
from prism.live.rms_client import (
    RmsClient,
    RmsOwnershipError,
    RmsValidationError,
    classify_order,
    filter_runs_by_ist_date,
    validate_pair_config,
    verify_started_run,
)


def _cfg() -> StrategyDefinition:
    return StrategyDefinition(
        id="orb_nifty_1m",
        version="1.0",
        kind="orb",
        underlying="NIFTY",
        strike_step=50,
        strike_offset=0,
        lots=1,
        lot_size=65,
        exit_at="15:05",
        option_sl_pct=Decimal("0.20"),
        option_target_pct=Decimal("0.40"),
        overall_sl_mtm=Decimal("2400"),
        max_daily_loss=5000.0,
        max_trades_per_day=2,
        fee_reserve=Decimal("100"),
        slippage_reserve=Decimal("0"),
    )


def _status_payload(strategy_id: int, opt_type: str, *, mode: str = "sandbox", status: str = "idle", active_run_id: int | None = None, live_enabled: bool = False, schedule_enabled: bool = False, offset: str = "ATM", sl_pct: float = 20.0, tgt_pct: float = 40.0, overall_sl: float = 2400.0, exit_time: str = "15:05", lots: int = 1, expiry_kind: str = "nearest") -> dict:
    return {
        "status": "success",
        "data": {
            "strategy_id": strategy_id,
            "mode": mode,
            "status": status,
            "active_run_id": active_run_id,
            "live_enabled": live_enabled,
            "schedule_enabled": schedule_enabled,
            "external_trigger_enabled": False,
            "underlying": "NIFTY",
            "exchange": "NFO",
            "product": "MIS",
            "exit_time": exit_time,
            "overall_sl_mtm": overall_sl,
            "trailing_enabled": False,
            "reentry_enabled": False,
            "legs": [
                {
                    "action": "BUY",
                    "option_type": opt_type,
                    "expiry_policy": expiry_kind,
                    "offset": offset,
                    "lots": lots,
                    "sl_pct": sl_pct,
                    "target_pct": tgt_pct,
                }
            ],
        },
    }


def _client(handler) -> RmsClient:
    return RmsClient(
        host="http://127.0.0.1:5000",
        api_key="SANDBOX_KEY_TEST_ONLY",
        timeout_seconds=2.0,
        transport=httpx.MockTransport(handler),
    )


def test_rms_client_pair_validation_swapped_ids_and_config_changes() -> None:
    cfg = _cfg()
    ce = _status_payload(10, "CE")["data"]
    pe = _status_payload(11, "PE")["data"]
    snap = validate_pair_config(ce, pe, cfg, ce_rms_id=10, pe_rms_id=11, require_idle=True)
    assert snap["ce_rms_id"] == 10 and snap["pe_rms_id"] == 11
    assert snap["expected_sl_pct"] == 20.0
    assert snap["expected_target_pct"] == 40.0

    # Swapped CE/PE IDs rejected!
    with pytest.raises(RmsValidationError, match="strategy_id|option_type|swapped|leg"):
        validate_pair_config(pe, ce, cfg, ce_rms_id=10, pe_rms_id=11, require_idle=True)
    # Matching IDs but swapped leg option_type rejected!
    with pytest.raises(RmsValidationError, match="option_type|swapped|leg"):
        validate_pair_config(
            _status_payload(10, "PE")["data"],
            _status_payload(11, "CE")["data"],
            cfg,
            ce_rms_id=10,
            pe_rms_id=11,
            require_idle=True,
        )

    # Identical CE/PE IDs rejected!
    with pytest.raises(RmsValidationError, match="distinct"):
        validate_pair_config(ce, ce, cfg, ce_rms_id=10, pe_rms_id=10, require_idle=True)

    # Live enabled, wrong SL% (e.g. fraction 0.20 instead of RMS percent 20.0!), scheduler on, extra lots, busy ID.
    bad_cases = [
        _status_payload(10, "CE", live_enabled=True)["data"],
        _status_payload(10, "CE", mode="live")["data"],
        _status_payload(10, "CE", schedule_enabled=True)["data"],
        _status_payload(10, "CE", sl_pct=0.20)["data"],
        _status_payload(10, "CE", tgt_pct=45.0)["data"],
        _status_payload(10, "CE", overall_sl=3000.0)["data"],
        _status_payload(10, "CE", exit_time="15:10")["data"],
        _status_payload(10, "CE", lots=2)["data"],
        _status_payload(10, "CE", status="running", active_run_id=501)["data"],
    ]
    for bad_ce in bad_cases:
        with pytest.raises(RmsValidationError):
            validate_pair_config(bad_ce, pe, cfg, ce_rms_id=10, pe_rms_id=11, require_idle=True)


def test_rms_client_stop_owned_refuses_replacement_run_and_non_sandbox() -> None:
    calls: list[tuple[str, dict]] = []
    state = {"active_run_id": 999, "mode": "sandbox"}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append((req.url.path, body))
        if req.url.path == "/api/v1/strategy/status":
            return httpx.Response(200, json=_status_payload(10, "CE", mode=state["mode"], status="running", active_run_id=state["active_run_id"]))
        if req.url.path == "/api/v1/strategy/stop":
            return httpx.Response(200, json={"status": "success", "data": {"stopped": True}})
        raise AssertionError(f"unexpected path {req.url.path}")

    client = _client(handler)
    # Different run took over strategy 10 (999 != expected 100) -> MUST NOT stop!
    with pytest.raises(RmsOwnershipError, match="run_id"):
        client.stop_owned(10, expected_run_id=100, mode="sandbox")
    assert all(p != "/api/v1/strategy/stop" for p, _ in calls)

    # Non-sandbox active mode -> MUST NOT stop!
    state["active_run_id"] = 100
    state["mode"] = "live"
    with pytest.raises(RmsOwnershipError, match="sandbox"):
        client.stop_owned(10, expected_run_id=100, mode="sandbox")
    assert all(p != "/api/v1/strategy/stop" for p, _ in calls)

    # Matching owned sandbox run -> stops cleanly.
    state["mode"] = "sandbox"
    res = client.stop_owned(10, expected_run_id=100, mode="sandbox")
    assert res["stopped"] is True
    assert any(p == "/api/v1/strategy/stop" for p, _ in calls)


def test_rms_client_missing_fields_truncation_and_utc_ist_filter() -> None:
    def bad_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/strategy/runs":
            # Truncated history: len(items) == limit and truncated flag or has_more.
            items = [{"run_id": i, "mode": "sandbox", "started_at": "2026-03-08T18:45:00Z"} for i in range(2)]
            return httpx.Response(200, json={"status": "success", "data": {"runs": items, "has_more": True}})
        return httpx.Response(200, json={"status": "success"})  # missing data!

    client = _client(bad_handler)
    with pytest.raises(RmsValidationError, match="missing"):
        client.status(10)
    with pytest.raises(RmsValidationError, match="truncat"):
        client.runs(10, limit=2)

    # UTC 2026-03-08T18:45:00Z == IST 2026-03-09 00:15:00!
    raw_runs = [
        {"run_id": 1, "mode": "sandbox", "started_at": "2026-03-08T18:45:00Z"},
        {"run_id": 2, "mode": "sandbox", "started_at": "2026-03-08T18:29:00Z"},  # IST 2026-03-08 23:59
        {"run_id": 3, "mode": "live", "started_at": "2026-03-09T04:00:00Z"},
    ]
    filtered = filter_runs_by_ist_date(raw_runs, ist_date="2026-03-09", mode="sandbox")
    assert [r["run_id"] for r in filtered] == [1]


def test_rms_client_fill_classification_and_run_verification() -> None:
    # Accepted zero fill can be PENDING (not failed/flat!).
    assert classify_order({"status": "OPEN", "quantity": 65, "filled_quantity": 0}) == "PENDING"
    assert classify_order({"status": "ACCEPTED", "quantity": 65, "filled_quantity": 0}) == "PENDING"
    assert classify_order({"status": "REJECTED", "quantity": 65, "filled_quantity": 0}) == "REJECTED"
    assert classify_order({"status": "CANCELLED", "quantity": 65, "filled_quantity": 0}) == "CANCELLED"
    # Partial fill MUST be classified distinctly from complete fill.
    assert classify_order({"status": "OPEN", "quantity": 65, "filled_quantity": 30}) == "PARTIAL"
    assert classify_order({"status": "COMPLETE", "quantity": 65, "filled_quantity": 30}) == "PARTIAL"
    # Late fill on CANCELLED order still registers filled qty!
    assert classify_order({"status": "CANCELLED", "quantity": 65, "filled_quantity": 65}) == "FILLED"
    assert classify_order({"status": "COMPLETE", "quantity": 65, "filled_quantity": 65}) == "FILLED"

    # Verify started run: allows <= 1 strike step (50 pts) drift, rejects 2 steps or wrong expiry/qty/side!
    ok_res = verify_started_run(
        {
            "run_id": 77,
            "mode": "sandbox",
            "status": "active",
            "legs": [
                {
                    "symbol": "NIFTY10MAR2625050CE",
                    "expiry": "2026-03-10",
                    "strike": 25050,
                    "option_type": "CE",
                    "action": "BUY",
                    "product": "MIS",
                    "quantity": 65,
                }
            ],
        },
        expected_expiry=date(2026, 3, 10),
        expected_strike=25000,
        expected_side="CE",
        expected_qty=65,
        strike_step=50,
        decision_spot=25020.0,
        fill_spot=25030.0,
        latency_ms=420.0,
    )
    assert ok_res["ok"] is True
    assert ok_res["strike_drift_steps"] == 1

    # 2 strike steps of drift (100 pts) fails verification!
    drift_res = verify_started_run(
        {
            "run_id": 77,
            "mode": "sandbox",
            "status": "active",
            "legs": [
                {
                    "symbol": "NIFTY10MAR2625100CE",
                    "expiry": "2026-03-10",
                    "strike": 25100,
                    "option_type": "CE",
                    "action": "BUY",
                    "product": "MIS",
                    "quantity": 65,
                }
            ],
        },
        expected_expiry=date(2026, 3, 10),
        expected_strike=25000,
        expected_side="CE",
        expected_qty=65,
        strike_step=50,
    )
    assert drift_res["ok"] is False
    assert "drift" in drift_res["reason"]

    # Wrong expiry fallback fails verification!
    exp_res = verify_started_run(
        {
            "run_id": 77,
            "mode": "sandbox",
            "status": "active",
            "legs": [
                {
                    "symbol": "NIFTY17MAR2625000CE",
                    "expiry": "2026-03-17",
                    "strike": 25000,
                    "option_type": "CE",
                    "action": "BUY",
                    "product": "MIS",
                    "quantity": 65,
                }
            ],
        },
        expected_expiry=date(2026, 3, 10),
        expected_strike=25000,
        expected_side="CE",
        expected_qty=65,
        strike_step=50,
    )
    assert exp_res["ok"] is False
    assert "expiry" in exp_res["reason"]


def test_review_fixes_rms_fail_open_underlying_and_orders_truncation() -> None:
    cfg = _cfg()
    pe = _status_payload(11, "PE")["data"]

    # Missing/non-false safety flags must fail closed.
    for flag in ("external_trigger_enabled", "trailing_enabled", "reentry_enabled"):
        bad = _status_payload(10, "CE")["data"]
        bad[flag] = "true"
        with pytest.raises(RmsValidationError):
            validate_pair_config(bad, pe, cfg, ce_rms_id=10, pe_rms_id=11)
        bad_missing = _status_payload(10, "CE")["data"]
        del bad_missing[flag]
        with pytest.raises(RmsValidationError):
            validate_pair_config(bad_missing, pe, cfg, ce_rms_id=10, pe_rms_id=11)

    # NaN sl_pct / target_pct must fail closed.
    bad_nan = _status_payload(10, "CE", sl_pct=float("nan"))["data"]
    with pytest.raises(RmsValidationError):
        validate_pair_config(bad_nan, pe, cfg, ce_rms_id=10, pe_rms_id=11)

    # Wrong underlying with matching strike/expiry/side/qty must fail verify_started_run.
    wrong_u = verify_started_run(
        {
            "run_id": 77,
            "mode": "sandbox",
            "status": "active",
            "legs": [
                {
                    "symbol": "BANKNIFTY10MAR2625000CE",
                    "expiry": "2026-03-10",
                    "strike": 25000,
                    "option_type": "CE",
                    "action": "BUY",
                    "product": "MIS",
                    "quantity": 65,
                }
            ],
        },
        expected_expiry=date(2026, 3, 10),
        expected_strike=25000,
        expected_side="CE",
        expected_qty=65,
        strike_step=50,
        expected_underlying="NIFTY",
    )
    assert wrong_u["ok"] is False
    assert "underlying" in wrong_u["reason"]

    # orders() hitting limit must raise truncation error.
    def trunc_orders(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"orders": [{"order_id": "1"}, {"order_id": "2"}]}})

    with pytest.raises(RmsValidationError, match="truncat"):
        _client(trunc_orders).orders(10, 77, limit=2)
