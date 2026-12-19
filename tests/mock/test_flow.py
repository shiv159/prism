import json
import socket
from dataclasses import replace
import duckdb
import pytest
from prism.core import Orb, exit_reason, option_strike
from prism.data import sample, load
from prism.demo import run
from prism.replay import replay
from prism.shadow import map_action, shadow_trace


def test_orb():
    bars = tuple(sample())
    orb = Orb("a")
    assert all(orb.decide(bars[:i]) is None for i in range(1, 20))
    first = orb.decide(bars[:20])
    assert (first.stop, first.target, first.strike) == (21999, 22032, 22000)
    assert orb.decide(bars[:25])  # unaccepted entry does not latch
    orb.accepted(first)
    assert orb.decide(bars[:25]) is None
    assert (
        exit_reason(first, replace(bars[20], low=21998, high=22040, close=22035))
        == "stop"
    )
    assert orb.decide(bars[:35]) is None and orb.latch == 0
    assert orb.decide(bars[:40]).side == "PE"
    assert option_strike(22025, 50, -1, 1) == 21950


def test_end_to_end(tmp_path, monkeypatch):
    def blocked(*args):
        pytest.fail("network attempted")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    result = run(tmp_path)
    folder = tmp_path / "mock"
    bars, quotes = load(folder / "fixture.duckdb")
    assert len(bars) == 375
    assert len(quotes) == 375 * 10
    assert [t["reason"] for t in result["trades"]] == [
        "stop",
        "stop",
        "target",
        "target",
    ]
    assert [t["strike"] for t in result["trades"]] == [22000, 22050, 22000, 21950]
    assert result["trades"][0]["entry"] == bars[20].at
    assert result["trades"][0]["buy"] == pytest.approx(105.05)
    assert result["summary"]["ending_capital"] == pytest.approx(
        20000 + sum(t["gross"] for t in result["trades"]) - result["summary"]["fees"]
    )
    assert result["equity"][-1]["equity"] == pytest.approx(
        result["summary"]["ending_capital"]
    )
    assert result["summary"]["gate"] == "HOLD"
    assert (
        duckdb.read_parquet(str(folder / "trades.parquet")).count("*").fetchall()[0][0]
        == 4
    )
    trace = json.loads((folder / "shadow.json").read_text())
    assert trace[0]["symbol"] == "NIFTY10MAR2622000CE"
    assert len(trace) == 8 and all(d["mode"] == "SHADOW" for d in trace)
    assert map_action(trace[0], [], "batch") == "HOLD"
    with pytest.raises(ValueError, match="duplicate"):
        shadow_trace(result["decisions"] * 2)
    small = replay(bars, quotes, [Orb("a"), Orb("b", offset=1)], capital=8000)
    assert any(e[2] == "rejected" for e in small["events"])
    with pytest.raises(ValueError, match="gap"):
        replay(bars[:10] + bars[11:], quotes, [Orb("a")])
    with pytest.raises(ValueError, match="unpriced"):
        replay(bars, {}, [Orb("a")])
    with pytest.raises(ValueError, match="incomplete"):
        replay(bars[:22], quotes, [Orb("a")])
