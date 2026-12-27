import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from prism import plugin_replay
from prism.app import main
from prism.plugins import discover, settings


def test_ema_plugin_matches_builtin_for_each_completed_candle():
    from prism.core.ema import evaluate_ema_crossover
    from prism.plugin_runtime import Runtime

    source = (Path(__file__).parents[1] / "strategies/ema_cross.py").read_text()
    plugin = Runtime(source, None)
    prices = [25000.0] * 16 + [25015.0, 24980.0, 25030.0, 24900.0]
    frame = pd.DataFrame(
        {"ts": [1772423100 + i * 60 for i in range(len(prices))], "close": prices}
    )
    expected = {s.ts: s.side for s in evaluate_ema_crossover(frame)}
    assert set(expected.values()) == {"CE", "PE"}
    for i, ts in enumerate(frame.ts):
        assert plugin.step(ts, frame.iloc[: i + 1]) == expected.get(ts)


HEADER = """STRATEGY = {"id": "dropin", "version": "1"}
RMS = {}
"""
CALC = (
    HEADER
    + """
def calculate_signals(df):
    return 'CE' if len(df) == 2 else None
"""
)
LOOP = (
    HEADER
    + """
PERSISTENT_STATE = {"seen": 0}
def run(runtime):
    while True:
        history = runtime.client.history(interval='2m')
        runtime.state["seen"] += 1
        yield 'CE' if len(history) == 1 and runtime.state["seen"] == 2 else None
"""
)


@pytest.mark.parametrize("source,purpose", [(CALC, "offline"), (LOOP, "analyzer")])
def test_drop_in_to_standalone(tmp_path, monkeypatch, source, purpose):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PRISM_HOST_PYTHON", sys.executable)
    path = tmp_path / "strategies"
    path.mkdir()
    plugin = path / "example.py"
    plugin.write_text(source)
    prepared = tmp_path / "prepared.json"
    prepared.write_text(
        json.dumps(dict(status="VERIFIED_READY", evidence_complete=True))
    )
    bars = pd.DataFrame(
        dict(
            open=[100.0, 101.0],
            high=102.0,
            low=99.0,
            close=101.0,
            volume=1.0,
            ts=[1772444100, 1772444160],
        )
    )

    def sessions(path):
        yield (
            dict(execution={}, capital=50000),
            "2026-03-02",
            "2026-03-02",
            50,
            bars,
            pd.DataFrame({"iv": []}),
            2,
        )

    monkeypatch.setattr(plugin_replay, "_sessions", sessions)
    assert main(["strategies", "list"]) == 0
    assert main(["validate", "--strategy", "dropin"]) == 0
    assert (
        main(
            [
                "backtest",
                "--strategy",
                "dropin",
                "--prepared",
                str(prepared),
                "--out",
                "run",
            ]
        )
        == 0
    )
    assert main(["compare", "--run", "run"]) == 0
    cmd = [
        "export",
        "--strategy",
        "dropin",
        "--purpose",
        purpose,
        "--run",
        "run",
        "--out",
    ]
    assert main(cmd + ["release"]) == 0
    receipt = json.loads((tmp_path / "release/release.json").read_bytes())
    assert receipt["offline_parity"] and not receipt["orders_enabled"]
    script = tmp_path / "release" / receipt["script"]
    tape = tmp_path / "run/tape.json"
    out = subprocess.check_output(
        [sys.executable, "-I", str(script), "--replay", str(tape)]
    )
    assert json.loads(out) == [{"ts": 1772444160, "side": "CE"}]
    plugin.write_text(source + "\n")
    assert main(cmd + ["changed"]) == 2
    plugin.write_text(source)
    tape.write_text("[]")
    assert main(cmd + ["tampered"]) == 2
    assert not (tmp_path / "changed").exists() and not (tmp_path / "tampered").exists()


def test_discovery_does_not_import_and_rejects_duplicate(tmp_path):
    (tmp_path / "a.py").write_text(CALC)
    (tmp_path / "b.py").write_text(CALC)
    (tmp_path / "c.py").write_text("raise AssertionError()")
    found, errors = discover(tmp_path)
    assert not found and len(errors) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"lots": True},
        {"strike": "OTM0"},
        {"stop_loss_pct": 100},
        {"entry_until": "16:00"},
        {"trail_y": 2},
        {"lock_profit": {}},
        {"unknown": 0},
    ],
)
def test_invalid_settings(invalid):
    with pytest.raises(ValueError):
        settings(invalid)


def test_future_read_and_unapproved_orders(tmp_path):
    for expr in ("df.close.shift(-1)", "client.placeorder()"):
        (tmp_path / "bad.py").write_text(
            HEADER + "def calculate_signals(df): return " + expr
        )
        assert not discover(tmp_path)[0]
