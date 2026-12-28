from datetime import datetime
from unittest.mock import Mock

import pandas as pd
import pytest

from prism import run_monitor as tools


@pytest.fixture
def client():
    api = Mock()
    api.strategystatus.return_value = dict(
        status="success",
        run=None,
        data=dict(id=7, status="stopped", current_run_id=None, live_enabled=False),
    )
    run = dict(
        id=42,
        strategy_id=7,
        mode="sandbox",
        stopped_at="2026-12-28T10:03:01+05:30",
        stop_reason="scheduler",
        pnl_realized=100,
    )
    api.strategyruns.return_value = dict(status="success", data=[run])
    order = dict(
        run_id=42,
        position_ref="abc",
        leg_id=1,
        symbol="NIFTYCE",
        exchange="NFO",
        product="MIS",
        qty=65,
        filled_qty=65,
        avg_fill_price=50,
        status="complete",
        filled_at="2026-12-28T10:01:02+05:30",
    )
    api.strategyorders.return_value = dict(
        status="success",
        data=[
            dict(order, kind="entry", action="BUY", broker_order_id="a"),
            dict(order, kind="exit_close_all", action="SELL", broker_order_id="b"),
        ],
    )
    api.strategyevents.return_value = dict(
        status="success",
        data=[
            dict(kind=k, run_id=42, strategy_id=7)
            for k in (
                "run_stopped",
                "run_stop_requested",
                "leg_exit_filled",
                "leg_entry_filled",
            )
        ],
    )
    return api


def test_scheduler_flat(client):
    assert tools.verify_run(client, 7, 42)["status"] == "passed"
    client.strategyorders.assert_called_once_with(strategy_id=7, run_id=42)


@pytest.mark.parametrize(
    "change",
    [
        dict(filled_qty=64),
        dict(position_ref="wrong"),
        dict(run_id=99),
        dict(broker_order_id="a"),
        dict(kind="exit_leg_manual"),
        dict(avg_fill_price=0),
    ],
)
def test_bad_exit(client, change):
    client.strategyorders.return_value["data"][1].update(change)
    assert tools.verify_run(client, 7, 42)["status"] == "failed"


def test_pending(client):
    client.strategyruns.return_value["data"][0].update(stopped_at=None)
    client.strategyorders.return_value["data"][1].update(
        status="pending", filled_qty=20
    )
    assert tools.verify_run(client, 7, 42)["status"] == "pending"


def test_manual_stop(client):
    client.strategyruns.return_value["data"][0]["stop_reason"] = "manual"
    assert tools.verify_run(client, 7, 42)["status"] == "failed"




@pytest.mark.parametrize("leg, expected", [(1, "passed"), (2, "failed")])
def test_stop_requires_matching_leg(client, leg, expected):
    client.strategyruns.return_value["data"][0]["stop_reason"] = "manual"
    client.strategyorders.return_value["data"][1]["kind"] = "exit_sl"
    client.strategyevents.return_value["data"][1].update(kind="leg_sl_hit", leg_id=leg)
    assert tools.verify_run(client, 7, 42)["status"] == expected


def test_reject_mismatched_product(client):
    client.strategyorders.return_value["data"][1].update(product="NRML")
    assert tools.verify_run(client, 7, 42)["status"] == "failed"


def test_monitor_pending_then_passed(monkeypatch, capsys, client):
    from prism import run_monitor
    import json

    monkeypatch.setattr(run_monitor, "_monitor_now", lambda: 12)
    monkeypatch.setattr(run_monitor, "_monitor_sleep", lambda delay: None)
    stopped = client.strategyruns.return_value
    running = dict(status="success", data=[dict(stopped["data"][0], stopped_at=None)])
    client.strategyruns.side_effect = [running, stopped]
    thread = run_monitor.monitor(client, 7, 42)
    assert thread.daemon
    thread.join(2)
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["status"] for r in reports] == ["pending", "passed"]
    assert reports[-1]["run_id"] == 42




def test_reversed_fills_never_pass(client):
    client.strategyorders.return_value["data"][1]["filled_at"] = (
        "2026-12-28T10:00:00+05:30"
    )
    assert tools.verify_run(client, 7, 42)["status"] == "failed"


def test_overdue_exit_is_not_reported_as_normal_pending(monkeypatch, client):
    from prism import run_monitor

    client.strategystatus.return_value["data"]["exit_time"] = "10:03"
    client.strategyruns.return_value["data"][0].update(
        stopped_at=None, started_at="2026-12-28T10:01:00+05:30"
    )
    overdue = datetime.fromisoformat("2026-12-28T10:05:00+05:30")
    monkeypatch.setattr(run_monitor, "_monitor_now", overdue.timestamp)
    report = tools.verify_run(client, 7, 42)
    assert report["status"] == "failed"
    assert "overdue" in report["reason"]


@pytest.mark.parametrize("value", [None, True, 1])
def test_run_verification_requires_live_disabled(client, value):
    client.strategystatus.return_value["data"]["live_enabled"] = value
    assert tools.verify_run(client, 7, 42)["status"] == "failed"
