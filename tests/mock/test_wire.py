import json
import time
import pytest
from prism.app import Workspace
from prism.wire import Market, PRICES, probe
from test_app import call


def wait_for(market, condition, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = market.snapshot()
        if condition(state):
            return state
        time.sleep(0.08)
    pytest.fail(str(state))


def test_loopback_feed(tmp_path):
    app = Workspace(tmp_path)
    market = app.market

    def post(action):
        status, data = call(app, "/market", {"action": action})
        assert status == 200
        return json.loads(data)

    assert call(app, "/market", dict(action="start", host="remote"))[0] == 400
    assert call(app, "/market", dict(action="start"), origin="http://other")[0] == 403
    assert json.loads(call(app, "/market")[1])["state"] == "Stopped"
    try:
        assert len(post("start")["checks"]) == 7
        first = wait_for(market, lambda s: s["state"] == "Streaming")
        assert {q["symbol"] for q in first["quotes"]} == set(PRICES)
        post("pause")
        wait_for(market, lambda s: s["state"] == "Stale")
        post("resume")
        wait_for(market, lambda s: s["state"] == "Streaming")
        post("drop")
        after = wait_for(
            market, lambda s: s["state"] == "Streaming" and s["connections"] >= 2
        )
        assert after["ticks"] > first["ticks"]
        assert post("stop")["state"] == "Stopped"
        assert not market.thread.is_alive()
    finally:
        if market.client:
            market.stop()


def test_bad_ticks():
    m = Market()
    now = int(time.time() * 1000)

    def quote(value, stamp):
        m.tick(
            dict(
                symbol="NIFTY",
                exchange="NSE_INDEX",
                data=dict(timestamp=stamp, ltp=value),
            )
        )

    quote(100, now - 4000)
    quote(float("nan"), now)
    quote(-1, now)
    quote(110, now + 60000)
    quote(101, now)
    quote(120, now)
    quote(122, now - 1)
    assert m.snapshot()["ticks"] == 1
    assert m.snapshot()["quotes"][0]["price"] == 101


def test_mode_guard():
    class WrongMode:
        def analyzerstatus(self):
            return dict(status="success", data=dict(analyze_mode=True, mode="live"))

    with pytest.raises(ValueError, match="Analyzer"):
        probe(WrongMode())


def test_analyzer_drift_blocks_stop(tmp_path):
    from prism.paper import Fixture

    class ChangedMode(Fixture):
        def analyzerstatus(self):
            if self.book:
                return {"status": "success", "data": None}
            return super().analyzerstatus()

        def strategystop(self, **kwargs):
            pytest.fail("Do not dispatch after analyzer drift")

    client = ChangedMode(tmp_path / "orders.json", "none")
    client.event = dict(
        run_id=1, action="BUY", symbol="NIFTY10MAR2622000CE", qty=65, avg_fill_price=105
    )
    with pytest.raises(ValueError, match="changed before stop"):
        probe(client)
