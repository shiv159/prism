"""Exercise the shipped rules using the same controlled CE and PE markets."""

from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from prism import plugin_offline, plugin_replay
from prism.plugin_runtime import inspect_plugin
from prism.rms import settings

@pytest.mark.parametrize(
    "name", ["ema_cross", "momentum", "ema_tunable", "momentum_tunable", "orb_nifty_1m"]
)
@pytest.mark.parametrize("side", ["CE", "PE"])
@pytest.mark.parametrize("outcome", ["stop", "target"])
def test_signal_to_exit(name, side, outcome):
    day = "2026-03-02"
    opening = int(pd.Timestamp(day + " 09:15", tz="Asia/Kolkata").timestamp())
    price = 25010.0 if side == "CE" else 24990.0
    spot = pd.DataFrame(
        dict(
            ts=[opening + 60 * i for i in range(23)],
            close=[25000.0] * 20 + [price] * 3,
            open=25000.0,
            volume=100.0,
        )
    )
    spot["low"] = spot[["open", "close"]].min(axis=1) - 1
    spot["high"] = spot[["open", "close"]].max(axis=1) + 1
    options = pd.DataFrame(
        dict(
            ts=spot.ts,
            underlying="NIFTY",
            expiry=day,
            strike=25000,
            opt_type=side,
            lot_size=65,
            tick_size=0.05,
            open=100.0,
            low=99.0,
            high=101.0,
            close=100.0,
            volume=10.0,
            oi=100,
            iv=22.0,
            fill_source="REAL",
            estimated=False,
        )
    )
    options.loc[21, "low" if outcome == "stop" else "high"] = (
        70 if outcome == "stop" else 150
    )
    source = Path("strategies", name + ".py").read_text()
    data = (
        dict(execution={}, capital=50000),
        day,
        day,
        50,
        spot,
        options,
        len(spot),
    )
    with patch.object(plugin_replay, "_sessions", return_value=[data]):
        result = plugin_replay.replay(
            source, "synthetic", settings(inspect_plugin(source)["rms"])
        )
    assert plugin_offline.decisions(source, result["tape"]) == result["decisions"]
    assert result["decisions"] == [dict(ts=spot.ts[20], side=side)]
    (trade,) = result["trades"]
    assert outcome in trade["reason"]
    assert trade["entry_ts"] == trade["exit_ts"] == spot.ts[21]
