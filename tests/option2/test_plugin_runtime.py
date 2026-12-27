from types import SimpleNamespace

import pandas as pd
import pytest

from prism.plugin_runtime import Runtime, inspect_plugin


HEADER = """
STRATEGY = {"id": "example", "version": "1.0"}
RMS = {"lots": 1}
"""
FRAME = pd.DataFrame({"close": [10, 11]})


def test_inspect_does_not_execute_defaults():
    source = (
        HEADER
        + """
def helper(x=1/0): pass
def calculate_signals(df): pass
"""
    )
    assert inspect_plugin(source) == {
        "strategy": {"id": "example", "version": "1.0"},
        "rms": {"lots": 1},
        "state": {},
    }


@pytest.mark.parametrize(
    "invalid",
    [
        "import os",
        "from openalgo import api",
        "import pandas as pd\ndef bad(): pd.read_csv('f')",
        "def bad(): client.placeorder()",
        "def bad(): client.strategy_start()",
        "def bad(): datetime.now()",
        "def bad(): exec('pass')",
        "def bad(): client.__dict__",
        "PERSISTENT_STATE = dict()",
        "RMS = {}",
        "def run(runtime): yield None",
        "print('start')",
    ],
)
def test_reject_unsupported_code(invalid):
    with pytest.raises(ValueError):
        inspect_plugin(HEADER + "def calculate_signals(df): pass\n" + invalid)


def test_vector_signal_reads_latest_row_only_and_keeps_input():
    source = (
        HEADER
        + """
import pandas as pd
def calculate_signals(df):
    df["signal"] = pd.Series(["PE", "CE"])
    return df
"""
    )
    assert Runtime(source, None).step(0, FRAME) == "CE"
    assert list(FRAME) == ["close"]


def test_evaluate_clock_read_only_client_and_restart():
    source = (
        HEADER
        + """
PERSISTENT_STATE = {"count": 0}
def evaluate(client, df, state, now):
    assert now.strftime("%H:%M") == "05:31"
    assert not hasattr(client, "unsafe")
    state["count"] += client.quotes()
    return "PE" if state["count"] == 2 else None
"""
    )
    client = SimpleNamespace(quotes=lambda: 1, unsafe=lambda: 1)
    first = Runtime(source, client)
    assert first.step(0, FRAME) is None
    second = Runtime(source, client, first.state)
    assert second.step(0, FRAME) == "PE"
    assert first.state == {"count": 1}


def test_run_preserves_generator_and_advances_context():
    source = (
        HEADER
        + """
PERSISTENT_STATE = {"elapsed": 0}
def run(runtime):
    start = runtime.now
    yield None
    runtime.state["elapsed"] = (runtime.now - start).total_seconds()
    yield "CE" if len(runtime.df) == 2 else "PE"
"""
    )
    runtime = Runtime(source, None)
    assert runtime.step(0, FRAME.iloc[:1]) is None
    assert runtime.step(60, FRAME) == "CE"
    assert runtime.state == {"elapsed": 60}
    with pytest.raises(ValueError, match="exited"):
        runtime.step(120, FRAME)


def test_invalid_signal_does_not_produce_a_trade():
    with pytest.raises(ValueError, match="signal"):
        Runtime(HEADER + "def calculate_signals(df): return True", None).step(0, FRAME)
