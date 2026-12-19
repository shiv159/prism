import json
import time
import socket
import pandas as pd
import pytest

from prism import dhan, streamtrade
from prism.app import Workspace, DEFAULT
from prism.history import built_in
from test_app import call
from test_wire import wait_for


def test_history_to_options(tmp_path, monkeypatch):
    monkeypatch.setattr(
        socket.socket, "connect", lambda *_: pytest.fail("external request")
    )
    app = Workspace(tmp_path)
    args = dict(first="2026-03-09", last="2026-03-11")
    for bad in [dict(token="x"), dict(last="2026-03-08"), dict(first="2020-02-01")]:
        assert call(app, "/dhan", args | bad)[0] == 400
    status, body = call(app, "/dhan", args)
    assert status == 201
    result = json.loads(body)
    assert result["rows"] == 1125
    frame = app.catalog.read(result["id"])
    original = built_in()
    expected = original[
        original.timestamp.str[:10].between(args["first"], args["last"])
    ]
    pd.testing.assert_frame_equal(
        frame, expected.reset_index(drop=True), check_dtype=False
    )
    assert call(app, "/runs", DEFAULT | args | dict(dataset=result["id"]))[0] == 201
    assert call(app, "/dhan", args) == (status, body)


def test_bad_dhan_alignment(monkeypatch):
    post = dhan.MockHistory.post

    def corrupt(self, endpoint, body):
        reply = post(self, endpoint, body)
        if endpoint.endswith("rollingoption"):
            reply["data"]["ce"]["timestamp"][1] += 1
        return reply

    monkeypatch.setattr(dhan.MockHistory, "post", corrupt)
    with pytest.raises(ValueError):
        dhan.download(streamtrade.DAY, streamtrade.DAY)


def test_no_incomplete_stale_or_duplicate_batch(tmp_path):
    run = streamtrade.Stream(tmp_path)
    row = dhan.download(streamtrade.DAY, streamtrade.DAY).iloc[0].to_dict()
    now = int(time.time() * 1000)
    for msg in streamtrade.packets(row, now - 4000):
        run.accept(msg)
    assert run.cursor == 0
    frames = list(streamtrade.packets(row, now))
    for msg in frames[:-1]:
        run.accept(msg)
    run.accept(frames[-1] | dict(exchange="NSE"))
    assert run.cursor == 0
    run.accept(frames[-1])
    for msg in frames:
        run.accept(msg)
    assert run.cursor == 1 and run.report["orders"] == []


def test_ws_paper_trade(tmp_path):
    app = Workspace(tmp_path)
    m = app.market

    def command(action):
        assert call(app, "/market", dict(action=action))[0] == 200

    try:
        command("trade")
        wait_for(m, lambda s: s["strategy"]["minutes"] >= 2)
        assert call(app, "/market", {"action": "stop"})[0] == 400
        command("pause")
        paused = wait_for(m, lambda s: s["state"] == "Stale")
        assert not paused["strategy"]["orders"]
        command("drop")
        wait_for(m, lambda s: s["connections"] == 2)
        command("resume")
        state = wait_for(m, lambda s: s["strategy"]["orders"], timeout=40)
        order = state["strategy"]["orders"][0]
        assert (
            order["symbol"],
            order["action"],
            order["qty"],
            order["avg_fill_price"],
        ) == ("NIFTY10MAR2622000CE", "BUY", 65, 105.05)
        command("flatten")
        closed = wait_for(m, lambda s: s["state"] == "Closed")["strategy"]
        assert [o["action"] for o in closed["orders"]] == ["BUY", "SELL"]
        assert not closed["positions"]
    finally:
        if m.client:
            m.stop()


def test_changed_stream_quotes_change_strategy(tmp_path):
    # The source has a breakout at 09:35. Change only the received spot packets.
    run = streamtrade.Stream(tmp_path)
    rows = dhan.download(streamtrade.DAY, streamtrade.DAY).iloc[:21]
    for row in rows.to_dict("records"):
        for msg in streamtrade.packets(row, int(time.time() * 1000)):
            if msg["symbol"] == "NIFTY":
                msg["data"].update(
                    open=22000, high=22001, low=21999, close=22000, ltp=22000
                )
            run.accept(msg)
    assert run.cursor == 21 and run.report["orders"] == []
