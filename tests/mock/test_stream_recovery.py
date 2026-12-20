"""Exercise actual SDK prefixes and interrupted mock strategy requests."""

import json
import time

import pytest
from prism import dhan, paper, streamtrade as st
from prism.app import Workspace
from test_strategies import profile, saved
from test_app import call

ATM = dict(source="options", leg="atm", revision=0)
OTM = ATM | dict(leg="otm")
PAIR = dict(legs=[ATM, OTM], capital=20000, loss=1000, limit=4)


@pytest.fixture(scope="module")
def quotes():
    return dhan.download(st.DAY, st.DAY).to_dict("records")


def feed(run, rows):
    for row in rows:
        for msg in st.packets(row, int(time.time() * 1000)):
            run.accept(msg)


def test_revisions_and_shared_contract(tmp_path, quotes):
    app = Workspace(tmp_path)
    p = saved(app, profile())
    selected = dict(source=p["id"], revision=1, leg="atm")
    options = PAIR | dict(legs=[ATM, selected])
    run = st.Stream(tmp_path, options)
    feed(run, quotes[:21])
    assert {x["owner"] for x in run.report["positions"]} == {"A", "B"}
    assert len({x["symbol"] for x in run.report["positions"]}) == 1
    disabled = saved(app, p | dict(enabled=False))
    for legs in [
        [selected],
        [selected | dict(revision=disabled["revision"])],
        [ATM, ATM],
        [],
        [ATM] * 5,
    ]:
        assert (
            call(app, "/market", dict(action="trade", options=PAIR | dict(legs=legs)))[
                0
            ]
            == 400
        )
    restored = st.Stream.recover(tmp_path, run.state["id"])
    assert restored.report["config"]["legs"]["B"]["profile"] == p
    restored.request_flatten()
    restored = st.Stream.recover(tmp_path, run.state["id"])
    assert restored.halt
    feed(restored, quotes[21:22])
    assert restored.report["status"] == "Closed"
    assert [o["action"] for o in restored.report["orders"]] == [
        "BUY",
        "BUY",
        "SELL",
        "SELL",
    ]
    assert not st.history(tmp_path)


def test_shared_entry_limit(tmp_path, quotes):
    run = st.Stream(tmp_path, PAIR | dict(limit=1))
    feed(run, quotes[:21])
    assert len(run.report["positions"]) == 1
    assert len(run.report["orders"]) == 1
    assert len(run.report["rejected"]) == 1


def test_recovery_parity(tmp_path, quotes, monkeypatch):
    expected = st.Stream(tmp_path, PAIR)
    feed(expected, quotes[:23])
    run = st.Stream(tmp_path, PAIR)
    feed(run, quotes[:20])
    key = run.state["id"]
    run = st.Stream.recover(tmp_path, key)
    original = paper.Fixture._post

    def interrupt(self, endpoint, payload):
        response = original(self, endpoint, payload)
        if endpoint == "strategy/start":
            raise InterruptedError
        return response

    with monkeypatch.context() as patch:
        patch.setattr(paper.Fixture, "_post", interrupt)
        with pytest.raises(InterruptedError):
            feed(run, quotes[20:21])
    app = Workspace(tmp_path)
    assert key in [x["id"] for x in json.loads(call(app, "/streams")[1])]
    market = app.market
    try:
        assert call(app, "/market", dict(action="restore", id=key))[0] == 200
        assert market.paused.is_set()
        run = market.strategy
        assert run.report["recovered"] == 1
        assert run.cursor == 21
        assert call(app, "/market", dict(action="suspend"))[0] == 200
    finally:
        if market.client:
            market.stop()
    run = st.Stream.recover(tmp_path, key)
    feed(run, quotes[20:23])
    assert run.state["timeline"] == expected.state["timeline"]
    # Compare the restored stream against an independent full-session SDK replay.
    replay = app.desk.start(
        dict(
            action="start", source="options", revision=0, day=st.DAY, loss=1000, limit=4
        )
    )
    elapsed = app.desk.command(
        dict(action="advance", id=replay["id"], cursor=0, step=22)
    )

    def fills(orders):
        return [
            (o["at"], o["symbol"], o["side"], o["filled"], o["price"])
            for o in orders
            if o["filled"]
        ]

    assert fills(elapsed["orders"]) == fills(run.desk.visible(run.state)["orders"])
    assert run.report["orders"] == expected.report["orders"]
    assert run.report["decisions"] == expected.report["decisions"]
    path = run.desk.root / "paper" / (key + ".json")
    path.write_text("[]")
    with pytest.raises(ValueError):
        st.Stream.recover(tmp_path, key)
    assert path.read_text() == "[]"


def test_checkpoint_integrity(tmp_path, quotes):
    run = st.Stream(tmp_path)
    feed(run, quotes[:2])
    key = run.state["id"]
    run.state["inputs"][1]["stamp"] += 60
    run.desk.commit(run.state)
    with pytest.raises(ValueError, match="Gap"):
        st.Stream.recover(tmp_path, key)
    run.state["config"]["limit"] = 8
    run.desk.path(key).write_text(json.dumps(run.state))
    with pytest.raises(ValueError):
        st.Stream.recover(tmp_path, key)


def test_four_legs_respect_filters_and_sizing(tmp_path, quotes):
    app = Workspace(tmp_path)
    template = profile()
    p = saved(app, template | dict(settings=template["settings"] | dict(lots=2)))
    late = saved(
        app,
        template
        | dict(name="Later", filters=template["filters"] | dict(start="10:00")),
    )
    legs = [
        ATM,
        OTM,
        ATM | dict(source=p["id"], revision=1),
        OTM | dict(source=late["id"], revision=1),
    ]
    run = st.Stream(tmp_path, PAIR | dict(legs=legs, capital=50000))
    feed(run, quotes[:21])
    assert {p["owner"]: p["qty"] for p in run.report["positions"]} == {
        "A": 65,
        "B": 65,
        "C": 130,
    }
    assert run.report["config"]["legs"]["D"]["profile"]["filters"]["start"] == "10:00"


def test_capital_contention(tmp_path, quotes):
    run = st.Stream(tmp_path, PAIR | dict(capital=10000))
    feed(run, quotes[:21])
    assert len(run.report["positions"]) == 1
    assert len(run.report["orders"]) == 1
    assert len(run.report["rejected"]) == 1


def test_mixed_index_futures_recovery(tmp_path):
    legs = [
        ATM,
        ATM | dict(market="BANKNIFTY"),
        dict(source="futures", leg="NIFTY", revision=0),
        dict(source="futures", leg="BANKNIFTY", revision=0),
    ]
    run = st.Stream(
        tmp_path, PAIR | dict(legs=legs, capital=2000000, limit=8, loss=5000)
    )
    assert all(len(f) == 3750 and f.index[-1] < st.OPEN for f in run.warm.values())
    source = st.producer(run)
    for row in source[:21]:
        for msg in st.packets(row, int(time.time() * 1000), run.universe):
            run.accept(msg)
    assert {p["owner"] for p in run.report["positions"]} == {"A", "B", "D"}
    assert run.report["risk"]["exposure"] > 0
    resumed = st.Stream.recover(tmp_path, run.state["id"])
    assert resumed.report["positions"] == run.report["positions"]
    resumed.request_flatten()
    for msg in st.packets(source[21], int(time.time() * 1000), resumed.universe):
        resumed.accept(msg)
    assert resumed.report["status"] == "Closed"
    audit = resumed.report["decisions"]
    assert len(audit) == len({row["decision_id"] for row in audit}) == 6
    assert all(
        row["paper_order_id"] and row["spot_close"] and row["expiry"] for row in audit
    )
    assert resumed.report["risk"]["exposure"] == 0
    assert not resumed.report["positions"]
