"""OpenAlgo-supplied broker candles and Prism batch decisions must agree."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from prism.core.decisions import IST
from prism.core.registry import (
    build_strategy_instance,
    load_strategy_registry,
    resolve_rule,
)
from prism.hosted import analyzer

OPEN = int(datetime(2026, 12, 24, 9, 15, tzinfo=IST).timestamp())
RULES = load_strategy_registry(Path("config/strategies.yaml")).strategies[:2]


def candles():
    values = [22000] * 15 + [22026, 21960, 22040, 22030, 21950, 22010]
    return pd.DataFrame(
        [
            dict(ts=OPEN + i * 60, open=p, high=p + 1, low=p - 1, close=p, volume=0)
            for i, p in enumerate(values)
        ]
    )


@pytest.mark.parametrize("definition", RULES, ids=lambda d: d.kind)
@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata"])
def test_broker_prefix_matches_full_session(definition, zone):
    bars = candles()
    strategy = build_strategy_instance(definition, "2026-12-29")
    expected = {s.ts: asdict(s) for s in strategy.evaluate_session(bars)}
    assert expected
    rule = resolve_rule(definition)
    frame = bars.set_index(
        pd.to_datetime(bars.ts, unit="s", utc=True).dt.tz_convert(zone)
    )
    for i, ts in enumerate(bars.ts):
        # Even if the SDK returns future rows, only the closed prefix is visible.
        row = analyzer.evaluate_close(frame.iloc[::-1], rule, OPEN, ts + 60)
        assert row["bar"]["ts"] == ts
        assert row["bar"]["close"] == bars.close[i]
        assert row["signal"] == expected.get(ts)
    with pytest.raises(ValueError, match="Incomplete"):
        analyzer.evaluate_close(frame.drop(frame.index[5]), rule, OPEN, OPEN + 960)


def test_analyzer_clock_and_no_live_fallback(monkeypatch, capsys):
    import json

    times = iter([OPEN + 915, OPEN + 915, OPEN + 962.2, OPEN + 962.3])
    waits = []
    monkeypatch.setattr(analyzer, "now", lambda: next(times))
    monkeypatch.setattr(analyzer, "sleep", waits.append)

    class Host:
        calls = 0

        def analyzerstatus(self):
            return {"data": {"analyze_mode": self.calls == 0}}

        def history(self, **kwargs):
            self.calls += 1
            assert kwargs == dict(
                symbol="NIFTY",
                exchange="NSE_INDEX",
                interval="1m",
                start_date="2026-12-24",
                end_date="2026-12-24",
                source="api",
            )
            data = candles()
            return data.set_index(pd.to_datetime(data.ts, unit="s", utc=True))

    host = Host()
    with pytest.raises(RuntimeError, match="Analyzer"):
        analyzer.record_session(host, RULES[0])
    assert host.calls == 1
    assert waits[0] == 47
    decision = json.loads(capsys.readouterr().out)
    assert decision["signal"]["side"] == "CE"
    assert decision["bar"]["ts"] == OPEN + 900
