import json
import socket

import pytest

from prism.app import DEFAULT, Workspace
from prism.strategies import OPTIONS
from test_app import call

START = dict(
    action="start", source="options", revision=0, day="2026-03-10", loss=1000, limit=4
)


@pytest.fixture
def app(tmp_path, monkeypatch):
    def blocked(*args):
        pytest.fail("no network in the terminal")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    return Workspace(tmp_path)


def request(app, body):
    status, data = call(app, "/simulation", body)
    assert status == 200
    return json.loads(data)


def move(app, state, step):
    return request(
        app, dict(id=state["id"], cursor=state["cursor"], action="advance", step=step)
    )


def test_simulated_session(app, tmp_path):
    assert call(app, "/terminal")[0] == 200
    s = request(app, START)
    assert s["current"]["time"] == "09:16" and len(s["equity"]) == 1
    assert not s["orders"] and not s["alerts"] and "timeline" not in s
    before = move(app, s, 19)
    assert before["current"]["time"] == "09:35" and not before["orders"]
    s = move(app, before, 1)
    assert [o["side"] for o in s["orders"]] == ["BUY", "BUY"]
    assert len(s["current"]["positions"]) == 2
    assert s["current"]["margin"] == 12025
    assert s["current"]["equity"] == pytest.approx(s["current"]["cash"] + 12025)
    assert sum(p["pnl"] for p in s["current"]["positions"]) == pytest.approx(
        s["current"]["unrealized"]
    )
    listed = json.loads(call(app, "/simulation")[1])
    assert (
        listed[0]["time"] == "09:36" and listed[0]["equity"] == s["current"]["equity"]
    )
    assert "timeline" not in listed[0]
    restarted = Workspace(tmp_path)
    assert request(restarted, dict(id=s["id"], action="resume")) == s
    stale = dict(action="advance", id=s["id"], cursor=19, step=1)
    assert call(restarted, "/simulation", stale)[0] == 409
    close = dict(action="close", id=s["id"], cursor=20, owner="atm")
    assert call(restarted, "/simulation", close | dict(owner="invalid"))[0] == 409
    s = request(restarted, close)
    assert [p["owner"] for p in s["current"]["positions"]] == ["otm"]
    assert s["orders"][-1]["reason"] == "manual"
    assert call(restarted, "/simulation", close)[0] == 409
    halt = dict(action="halt", id=s["id"], cursor=s["cursor"])
    s = request(restarted, halt)
    assert s["halted"] and not s["current"]["positions"]
    assert s["current"]["margin"] == 0
    assert call(restarted, "/simulation", stale | dict(cursor=s["cursor"]))[0] == 409


def test_risk_exit(app):
    s = request(app, START | dict(source="futures", loss=1000, limit=3))
    s = move(app, s, 30)
    assert any(a["name"] == "account_loss_hit" for a in s["alerts"])
    assert s["orders"][-1]["status"] == "SDK exit"
    assert s["orders"][-1]["side"] == "SELL"
    assert not s["current"]["positions"]
    while s["cursor"] < 374:
        s = move(app, s, 30)
    assert any(o["status"] == "Rejected" for o in s["orders"])
    assert s["current"]["time"] == "15:30"
    assert not s["current"]["positions"] and not s["current"]["margin"]


def test_futures_exit(app):
    s = move(app, request(app, START | dict(source="futures", loss=5000, limit=3)), 20)
    assert s["current"]["positions"][0]["owner"] == "BankTrend"
    s = request(app, dict(id=s["id"], action="halt", cursor=s["cursor"]))
    assert s["halted"] and not s["current"]["positions"]
    assert s["orders"][-1]["reason"] == "manual"


def test_saved_strategy_caps(app):
    body = dict(
        name="Small",
        enabled=True,
        kind="options",
        revision=0,
        id=None,
        settings=DEFAULT | dict(capital=1000, limit=2, loss=500),
        filters=OPTIONS,
    )
    saved = json.loads(call(app, "/profiles", body)[1])
    start = START | dict(source=saved["id"], revision=1)
    assert call(app, "/simulation", start)[0] == 400
    start.update(loss=500, limit=2)
    s = move(app, request(app, start), 25)
    assert s["orders"] and all(o["reason"] == "margin" for o in s["orders"])
    assert not s["current"]["positions"]
    assert call(app, "/profiles", saved | dict(enabled=False))[0] == 201
    assert call(app, "/simulation", start | dict(revision=2))[0] == 400


@pytest.mark.parametrize(
    "overrides",
    [
        dict(source="live"),
        dict(day="2026-03-01"),
        dict(limit=False),
        dict(loss=0),
        dict(action="submit"),
        dict(action="resume", id="../"),
    ],
)
def test_refusal(app, overrides):
    assert call(app, "/simulation", START | overrides)[0] == 400
    assert call(app, "/simulation", START, origin="https://invalid.example")[0] == 403
