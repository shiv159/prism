import json
from types import SimpleNamespace

import pandas as pd
import pytest

from prism import plugin_replay as sim
from prism.plugins import DEFAULTS


def sample():
    ts = 1772423100
    bars = pd.DataFrame(
        dict(
            open=24990.0,
            high=25010.0,
            low=24980.0,
            close=[25000.0, 25010.0, 24990.0],
            volume=1.0,
            ts=[ts, ts + 60, ts + 120],
        )
    )
    options = pd.DataFrame(
        dict(
            ts=bars.ts,
            strike=25000,
            opt_type="CE",
            lot_size=65,
            tick_size=0.05,
            open=100.0,
            low=[99.0, 70.0, 99.0],
            high=[101.0, 150.0, 101.0],
            close=100.0,
            oi=[100, 110, 120],
            iv=[22.0, 23.0, 24.0],
            volume=10.0,
        )
    )
    return (
        dict(execution=dict(slippage_ticks=2), capital=50000),
        "2026-03-02",
        "2026-03-02",
        50,
        bars,
        options,
        3,
    )


SOURCE = """
STRATEGY = {"id":"sample","version":"1"}
RMS = {}
PERSISTENT_STATE = {"sent":False}
def evaluate(client,df,state,now):
    if not state.get("sent"):
        state["sent"] = True
        return "CE"
    if client.positionbook()["data"]:
        return "PE"
"""


def test_independent_replays_next_open_and_ambiguous_exit(monkeypatch):
    monkeypatch.setattr(sim, "_sessions", lambda path: [sample()])
    result = sim.replay(SOURCE, "manifest.json", DEFAULTS)
    json.dumps(result, allow_nan=False)
    assert result["decisions"] == [{"ts": 1772423100, "side": "CE"}]
    (trade,) = result["trades"]
    assert trade["entry_ts"] == trade["exit_ts"] == 1772423160
    assert trade["entry_price"] == 100.10
    assert trade["reason"] == "stop_loss"
    assert result["net_pnl"] < trade["gross_pnl"] < 0
    assert result["sensitivity"]["affected_entries"] == [1772423160]
    assert result["sensitivity"]["net_pnl"] > 0
    assert result["tape"][0]["steps"][1]["reads"][0]["method"] == "positionbook"


def test_missing_entry_not_filled_later(monkeypatch):
    data = sample()
    data = (*data[:5], data[5].drop(index=1), 3)
    monkeypatch.setattr(sim, "_sessions", lambda path: [data])
    with pytest.raises(ValueError, match="Missing observed option candle"):
        sim.replay(SOURCE, "manifest.json", DEFAULTS)


def test_only_complete_history_and_chain():
    _, _, expiry, step, bars, options, _ = sample()
    client = sim._Client(False)
    client.session(expiry, step, options)
    client.frame = bars.iloc[:2]
    client.ts = int(client.frame.ts.iloc[-1])
    client.atm = 25000
    client.close = 25010.0
    assert client.history(interval="3m").empty
    assert client.history(interval="2m").close.tolist() == [25010.0]
    ce = client.optionchain()["chain"][0]["ce"]
    assert ce["iv"] == 23.0
    assert client.history(ce["symbol"], "NFO", "2m").oi.tolist() == [110]
    with pytest.raises(ValueError, match="quotes"):
        client.quotes("NIFTY", "NSE_INDEX")


@pytest.mark.parametrize(
    ("settings", "reason", "floor"),
    [
        (dict(trail_x=5, trail_y=5), "trailing_stop", 95.0),
        (dict(trail_x=5), "trailing_stop", 110.0),
        (
            dict(
                lock_profit=dict(
                    mode="lock_and_trail",
                    if_profit_reaches=500,
                    lock_profit=300,
                    trail_step=200,
                )
            ),
            "lock_profit",
            113.0,
        ),
    ],
)
def test_ratchets_and_gap(settings, reason, floor):
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    rms = DEFAULTS | settings
    bar = SimpleNamespace(open=100.0, high=115.0, low=99.0, close=114.0)
    assert p.evaluate(bar, rms, False, False) is None
    assert p.floor(rms) == (floor, reason)
    bar.open = 90.0
    assert p.evaluate(bar, rms, False, False) == (90.0, reason)


def test_trailing_changes_later_position_read(monkeypatch):
    data = sample()
    options = data[5]
    options.loc[1, ["high", "low", "close"]] = [115.0, 99.0, 114.0]
    monkeypatch.setattr(sim, "_sessions", lambda path: [data])
    result = sim.replay(SOURCE, "manifest.json", DEFAULTS | {"trail_x": 5})
    assert result["sensitivity"]["changed_signals"] == [1772423160]
    assert result["sensitivity"]["affected_entries"] == [1772423160]
    assert result["trades"][0]["exit_ts"] == 1772423220


def test_run_reads_are_filtered_newest_first():
    client = sim._Client(False)
    client.runs = [
        dict(id=1, side="CE", stopped_at="past"),
        dict(id=2, side="PE", stopped_at=None),
    ]
    assert client.strategyruns(limit=1)["data"] == client.runs[1:]
    assert client.strategyruns("CE")["data"] == client.runs[:1]
    assert client.strategystatus("PE")["run"] == client.runs[1]
    assert client.strategystatus()["data"] == dict(status="running", current_run_id=2)
    assert client.strategystatus("CE")["run"] is None


def test_quotes_and_history_recording():
    _, _, expiry, step, bars, options, _ = sample()
    client = sim._Client(True)
    options.loc[1, "iv"] = -1.0
    client.frame = bars.iloc[:2].copy()
    client.frame.loc[1, "close"] = 25000.123456789123
    client.ts = int(client.frame.ts.iloc[-1])
    client.atm = 25000
    client.close = 25010.0
    client.session(expiry, step, options)
    client.reads = []
    frame = client.history()
    result = client.reads[-1]["result"]
    split = json.loads(result["__frame__"])
    assert split["data"][1][3] == frame.close.iloc[-1]
    assert split["index"][0] == frame.index[0].isoformat()
    assert client.quotes("NIFTY", "NSE_INDEX")["data"]["volume"] == 2
    ce = client.optionchain()["chain"][0]["ce"]
    assert ce["volume"] == 20 and ce["iv"] is None
    client.session(expiry, step, options.iloc[1:])
    assert "volume" not in client.optionchain()["chain"][0]["ce"]
