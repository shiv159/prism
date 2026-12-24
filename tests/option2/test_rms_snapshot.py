import json
from copy import deepcopy

import pytest

from prism.hosted.rms_snapshot import map_rms_capture
from prism.parity.execution import compare_execution

from test_hosted_rms import Fake

IDS = {"CE": 1, "PE": 2}
STAMP = "2026-12-22T20:00:00+00:00"


def response(data):
    return dict(status="success", data=data)


@pytest.fixture
def pair():
    captures = {}
    for side, sid in IDS.items():
        leg = dict(
            segment="options",
            position="B",
            lots=1,
            option_type=side,
            strike_mode="atm",
            atm_offset="ATM",
            expiry="weekly",
            risk_unit="percent",
            sl_pts=20,
            target_pts=40,
        )
        data = dict(
            id=sid,
            strategy_kind="batch",
            strategy_type="intraday",
            underlying="NIFTY",
            product="MIS",
            exit_time="15:05",
            overall_sl_mtm=2400,
            overall_target_mtm=None,
            lock_profit=None,
            trail_sl_to_entry=False,
            scheduler=None,
            live_enabled=False,
            webhook_locked=True,
            current_run_id=None,
            status="stopped",
            legs=[leg],
        )
        captures[side] = dict(
            status=dict(response(data), run=None),
            runs=response([]),
            orders=response([]),
            events=response([]),
        )
    captures["CE"]["runs"]["data"].append(
        dict(
            id=10,
            strategy_id=1,
            mode="sandbox",
            started_at=STAMP,
            stopped_at="2026-12-23T05:00:00+00:00",
            stop_reason="manual",
            pnl_realized=50,
            trigger_source="manual",
        )
    )
    captures["CE"]["orders"]["data"].append(
        dict(
            id=20,
            run_id=10,
            broker_order_id="fixture",
            symbol="NIFTY29DEC2624000CE",
            exchange="NFO",
            product="MIS",
            action="BUY",
            qty=65,
            filled_qty=65,
            status="complete",
            avg_fill_price=100,
        )
    )
    captures["CE"]["events"]["data"].append(
        dict(
            id=30,
            run_id=10,
            strategy_id=1,
            ts=STAMP,
            kind="order",
            severity="info",
            message="private",
            payload={"extra": "private"},
        )
    )
    return captures


def test_aggregate_is_not_fill_or_ownership(pair, tmp_path):
    original = deepcopy(pair)
    result = map_rms_capture(pair, IDS)
    assert original == pair
    assert "private" not in json.dumps(result)
    assert result["runs"][0]["session_date"] == "2026-12-23"
    assert "gross_pnl" not in result["runs"][0]
    assert result["orders"][0]["status"] == "filled"
    assert result["orders"][0]["filled_quantity"] == 65
    assert not result["fills"] and not result["complete"] and not result["eligible"]
    assert "configuration_mismatch" not in result["gaps"]
    fake = Fake(tmp_path / "guard")
    fake.data = result
    assert not fake.state()["flat"]
    assert fake.start()["status"] == "blocked" and not fake.calls


def test_diagnostics(pair):
    side = pair["CE"]
    side["status"]["data"].update(
        current_run_id=99, live_enabled=True, webhook_locked=False
    )
    side["runs"]["data"][0].update(mode="live", trigger_source="scheduler")
    side["orders"]["data"][0].update(run_id=11, status="open", filled_qty=1)
    result = map_rms_capture(pair, IDS, run_limit=1, event_limit=1)
    assert {
        "runs_possibly_truncated",
        "events_possibly_truncated",
        "inconsistent_current_run",
        "configuration_mismatch",
        "non_sandbox_run",
        "external_trigger",
        "unlinked_orders",
        "outstanding_order",
        "webhook_unlocked",
    } <= set(result["gaps"])
    assert result["orders"][0]["status"] == "partial"


@pytest.mark.parametrize(
    "change", [{"strategy_id": 2}, {"id": True}, {"started_at": "2026-12-23"}]
)
def test_invalid_capture(pair, change):
    pair["CE"]["runs"]["data"][0].update(change)
    with pytest.raises(ValueError, match="Invalid Strategy API capture"):
        map_rms_capture(pair, IDS)


def test_missing_quantity(pair):
    pair["CE"]["orders"]["data"][0].update(filled_qty=None)
    assert "missing_fill_quantity" in map_rms_capture(pair, IDS)["gaps"]


def test_execution_reports_capture_gaps(pair, tmp_path):
    rms = tmp_path / "capture.json"
    capture = map_rms_capture(pair, IDS)
    rms.write_text(json.dumps(capture))
    report = compare_execution(tmp_path / "events", rms, tmp_path)
    assert report["capture_gaps"] == capture["gaps"]
    assert report["verdicts"]["E"] == "FAIL"
    assert not report["promotion_allowed"]


def test_mixed_evidence_blocks_guard(tmp_path):
    fake = Fake(tmp_path / "guard")
    fake.start()
    fake.close()
    fake.data["events"].append(
        dict(rms_strategy_id=1, rms_run_id=1, resolved=True, mode="live")
    )
    assert not fake.state()["eligible"]
    assert fake.start("PE")["status"] == "blocked" and len(fake.calls) == 1
