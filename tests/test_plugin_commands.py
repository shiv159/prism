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
    monkeypatch.delenv("OPENALGO_HOST", raising=False)
    monkeypatch.delenv("OPENALGO_API_KEY", raising=False)
    monkeypatch.setattr("openalgo.api", lambda **kw: pytest.fail("Export dialed OpenAlgo"))
    monkeypatch.setattr("socket.create_connection", lambda *a, **kw: pytest.fail("Unexpected network"))
    if purpose == "analyzer":
        assert main(["export", "--strategy", "dropin", "--run", "run",
                     "--sandbox-recurring", "--out", "recurring"]) == 0
        receipt = json.loads((tmp_path / "recurring/release.json").read_text())
        assert receipt["rms_names"] == ["Prism_dropin_CE", "Prism_dropin_PE"]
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
        {"lots": 51},
        {"strike": "OTM0"},
        {"stop_loss_pct": 100},
        {"target_pct": 100.01},
        {"trail_x": 100.01},
        {"trail_x": 10, "trail_y": 100.01},
        {"entry_until": "16:00"},
        {"trail_y": 2},
        {"lock_profit": {}},
        {"lock_profit": {"mode": "lock", "if_profit_reaches": 1000, "lock_profit": 1000}},
        {"lock_profit": {"mode": "lock", "if_profit_reaches": 1000, "lock_profit": -1}},
        {"lock_profit": {"mode": "lock", "if_profit_reaches": 1000, "lock_profit": False}},
        {"lock_profit": {"mode": "lock", "if_profit_reaches": 0, "lock_profit": 0}},
        {"unknown": 0},
    ],
)
def test_invalid_settings(invalid):
    with pytest.raises(ValueError):
        settings(invalid)


def test_valid_boundary_settings():
    assert settings({"lots": 50, "target_pct": 100, "trail_x": 100, "trail_y": 100})["lots"] == 50
    lock_zero = {"mode": "lock", "if_profit_reaches": 1000, "lock_profit": 0}
    assert settings({"lock_profit": lock_zero})["lock_profit"] == lock_zero
    lock_trail_zero = {
        "mode": "lock_and_trail",
        "if_profit_reaches": 1000,
        "lock_profit": 0,
        "trail_step": 500,
    }
    assert settings({"lock_profit": lock_trail_zero})["lock_profit"] == lock_trail_zero


def test_future_read_and_unapproved_orders(tmp_path):
    for expr in ("df.close.shift(-1)", "client.placeorder()"):
        (tmp_path / "bad.py").write_text(
            HEADER + "def calculate_signals(df): return " + expr
        )
        assert not discover(tmp_path)[0]


def test_empty_strategy_cli_argument_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "strategies").mkdir()
    assert main(["backtest", "--strategy", "", "--prepared", "p.json", "--out", "out"]) == 2
    assert "No valid plugin" in capsys.readouterr().err


def test_backtest_and_export_reject_existing_out_before_running(tmp_path, monkeypatch, capsys):
    from prism import plugins

    monkeypatch.chdir(tmp_path)
    (tmp_path / "strategies").mkdir()
    (tmp_path / "strategies" / "s.py").write_text(CALC)
    prepared = tmp_path / "prepared.json"
    prepared.write_text(json.dumps(dict(status="VERIFIED_READY", evidence_complete=True)))
    existing = tmp_path / "existing"
    existing.mkdir()

    def boom(*a, **k):
        raise AssertionError("expensive work should not run when --out exists")

    monkeypatch.setattr(plugin_replay, "replay", boom)
    assert main(["backtest", "--strategy", "dropin", "--prepared", str(prepared), "--out", str(existing)]) == 2
    assert "should not run" not in capsys.readouterr().err

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "plugin.json").write_text(json.dumps(dict(live_enabled=False, artifacts={})))
    monkeypatch.setattr(plugins, "_verify_release", boom)
    assert main(["export", "--strategy", "dropin", "--run", str(run_dir), "--out", str(existing)]) == 2
    err = capsys.readouterr().err
    assert "should not run" not in err and str(existing) in err


def test_standalone_replay_timeout(monkeypatch, tmp_path):
    from prism import plugins


    def timeout_run(*args, **kwargs):
        assert kwargs.get("timeout") is not None
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(plugins.subprocess, "run", timeout_run)
    with pytest.raises(ValueError, match="timed out"):
        plugins._verify_release(sys.executable, tmp_path / "strategy.py", tmp_path)
