from unittest.mock import Mock
import pytest
from prism.app import main
from prism.analyzer_cli import find_pair, connect


def test_pair_exact_unique():
    client = Mock()
    rows = [
        dict(name="Prism_ema_cross_" + side, id=i)
        for i, side in enumerate(("PE", "CE"), 1)
    ]
    client.strategylist.return_value = dict(status="success", data=rows)
    assert find_pair(client, "ema_cross") == [2, 1]
    rows.append(rows[0])
    with pytest.raises(ValueError):
        find_pair(client, "ema_cross")
    with pytest.raises(ValueError):
        find_pair(client, "ema")


def test_local_only(monkeypatch):
    monkeypatch.setenv("OPENALGO_HOST", "https://example.com")
    monkeypatch.setenv("OPENALGO_API_KEY", "test")
    with pytest.raises(ValueError):
        with connect():
            pytest.fail()


def test_discovery_opt_in():
    assert (
        main(
            [
                "export",
                "--strategy",
                "momentum",
                "--run",
                "missing",
                "--out",
                "unused",
                "--discover-rms",
            ]
        )
        == 2
    )


def test_momentum_recovery_keeps_account_guard():
    from pathlib import Path
    from prism.plugin_runtime import Runtime
    from unittest.mock import Mock
    import pandas as pd

    source = Path("strategies/momentum.py").read_text()
    client = Mock()
    frame = pd.DataFrame(
        {
            "ts": [1772423100 + i * 60 for i in range(23)],
            "close": [22000] * 20 + [22010, 22010, 21950],
        }
    )
    runtime = Runtime(source, client)
    assert (
        runtime.step(int(frame.ts.iloc[20]), frame.iloc[:21], state_only=True) is None
    )
    assert runtime.state == {"last_direction": "CE"}
    assert runtime.step(int(frame.ts.iloc[21]), frame.iloc[:22]) is None
    client.positionbook.assert_not_called()
    client.positionbook.return_value = dict(
        status="success", data=[dict(quantity="65")]
    )
    assert runtime.step(int(frame.ts.iloc[22]), frame) is None
    client.positionbook.assert_called_once()
    assert runtime.state == {"last_direction": "PE"}
    client.positionbook.return_value = dict(status="success", data=[])
    assert Runtime(source, client).step(int(frame.ts.iloc[22]), frame) == "PE"
    client.positionbook.return_value = dict(status="error")
    with pytest.raises(ValueError):
        Runtime(source, client).step(int(frame.ts.iloc[22]), frame)
