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


@pytest.mark.parametrize("bad_state", [{"extra": 1}, {}, {"count": 1, "extra": 2}])
def test_restored_state_keys_validated_in_init(bad_state):
    source = (
        HEADER
        + """
PERSISTENT_STATE = {"count": 0}
def evaluate(client, df, state, now):
    return None
"""
    )
    with pytest.raises(ValueError, match="PERSISTENT_STATE"):
        Runtime(source, None, state=bad_state)


def test_allows_ordinary_names_and_df_query_while_blocking_restricted_ops():
    source = (
        HEADER
        + """
def calculate_signals(df):
    query = 1
    load = 2
    save = False
    if query and load and not save:
        filtered = df.query("close > 10")
        return "CE" if len(filtered) else None
    return None
"""
    )
    assert Runtime(source, None).step(0, FRAME) == "CE"
    for bad in (
        "import numpy as np\ndef f(): return np.load('x.npy')",
        "import numpy as np\ndef f(): return np.save('x.npy', [])",
        "import numpy as np\ndef f(): return np.load",
        "def f(): return eval('1')",
        "def f(): return exec('pass')",
        "def f(client): return client.placeorder()",
        "def f(): return load('x.npy')",
    ):
        with pytest.raises(ValueError):
            inspect_plugin(HEADER + "def calculate_signals(df): return None\n" + bad)


def test_resample_minutes_preserves_missing_closing_iv_and_oi_and_handles_empty_bucket():
    from datetime import timedelta, timezone
    from prism.plugin_runtime import resample_minutes

    ist = timezone(timedelta(hours=5, minutes=30))
    idx = pd.to_datetime(
        [
            "2026-03-02 09:15:00",
            "2026-03-02 09:16:00",
            # Empty 2m bucket at 09:17-09:18
            "2026-03-02 09:19:00",
            "2026-03-02 09:20:00",
        ]
    ).tz_localize(ist)
    frame = pd.DataFrame(
        dict(
            open=[100.0, 101.0, 102.0, 103.0],
            high=[101.0, 102.0, 103.0, 104.0],
            low=[99.0, 100.0, 101.0, 102.0],
            close=[101.0, 102.0, 103.0, 104.0],
            volume=[100.0, float("nan"), 50.0, 25.0],
            iv=[21.0, float("nan"), float("nan"), 22.5],
            oi=[123.0, float("nan"), 400.0, 450.0],
        ),
        index=idx,
    )
    out = resample_minutes(frame, "2m")
    assert len(out) == 2
    assert pd.isna(out["volume"].iloc[0])
    assert pd.isna(out["iv"].iloc[0])
    assert pd.isna(out["oi"].iloc[0])
    assert (out["volume"].iloc[1], out["iv"].iloc[1], out["oi"].iloc[1]) == (75.0, 22.5, 450.0)
