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


@pytest.mark.parametrize(
    "host",
    ["https://example.com:5000", "http://127.0.0.1:5000/unexpected"],
)
def test_analyzer_rejects_nonlocal_hosts_before_api_use(monkeypatch, host):
    monkeypatch.setenv("OPENALGO_HOST", host)
    monkeypatch.setenv("OPENALGO_API_KEY", "local-test-key")
    monkeypatch.setenv("STRATEGY_ID", "temporary-test")

    with pytest.raises(ValueError, match="Invalid Analyzer environment"):
        analyzer._validate_environment()


def test_analyzer_clock_and_no_live_fallback(monkeypatch, capsys):
    import json

    times = iter([OPEN + 915, OPEN + 915, OPEN + 962.2, OPEN + 962.3])
    waits = []
    monkeypatch.setattr(analyzer, "now", lambda: next(times))
    monkeypatch.setattr(analyzer, "sleep", waits.append)

    class Host:
        calls = 0

        def analyzerstatus(self):
            enabled = self.calls == 0
            return {
                "status": "success",
                "data": {
                    "analyze_mode": enabled,
                    "mode": "analyze" if enabled else "live",
                },
            }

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
    assert set(decision["timing_ms"]) == {"analyzer", "history", "evaluate", "reconcile", "checkpoint", "dispatch"}
    assert decision["bar"]["ts"] == OPEN + 900


@pytest.mark.parametrize("case", ["start", "busy", "live", "limit", "loss", "drift", "partial", "stale"])
def test_rms_handoff(monkeypatch, case, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("STRATEGY_ID", "test_yaml")
    rule = RULES[1]
    close = OPEN + 960
    monkeypatch.setattr(analyzer, "now", lambda: close + (6 if case == "stale" else 2))
    calls = []

    class Host:
        def analyzerstatus(self):
            return dict(status="success", data=dict(analyze_mode=case != "live", mode="analyze"))

        def strategystatus(self, *, strategy_id):
            leg = dict(option_type="CE" if strategy_id == 1 else "PE", segment="options",
                       position="B", lots=1, expiry="weekly", strike_mode="atm", atm_offset="ATM",
                       risk_unit="percent", sl_pts=25 if case == "drift" else 20, target_pts=40)
            data = dict(id=strategy_id, underlying="NIFTY", underlying_exchange="NSE_INDEX",
                        product="MIS", pricetype="MARKET", strategy_kind="batch",
                        strategy_type="intraday", exit_time="15:05", scheduler=None,
                        overall_sl_mtm=2400, overall_target_mtm=None, trail_sl_to_entry=False,
                        lock_profit=None, daily_loss_limit_inr=None, entry_time=None, live_enabled=False, legs=[leg],
                        status="running" if case == "busy" else "stopped", current_run_id=None)
            return dict(status="success", data=data, run=None)

        def strategyruns(self, *, strategy_id, limit):
            rows = []
            if case == "limit" or (case == "loss" and strategy_id == 1):
                rows.append(dict(id=strategy_id, strategy_id=strategy_id, started_at="2026-12-24T09:20:00+05:30",
                                 stopped_at="2026-12-24T09:21:00+05:30", mode="sandbox",
                                 pnl_realized=-2500 if case == "loss" else 0))
            return dict(status="success", data=rows)

        def strategystart(self, **kwargs):
            calls.append(kwargs)
            return dict(status="success", mode="sandbox", run_id=8,
                        legs=[dict(ok=True, acknowledged=case != "partial", symbol="TESTPE")])

    def start():
        return analyzer.start_rms(Host(), rule, dict(ts=close-60, side="PE"), close, [1, 2])

    if case in ("live", "drift", "partial", "stale"):
        with pytest.raises(RuntimeError):
            start()
        if case == "partial":
            with pytest.raises(RuntimeError, match="Unconfirmed"):
                start()
    elif case == "start":
        assert start() == dict(run_id=8, symbol="TESTPE")
        assert start() == "duplicate"
    else:
        assert start() == ("busy" if case == "busy" else "daily_limit")
    if case in ("partial", "start"):
        monkeypatch.setattr(analyzer, "sleep", lambda _: pytest.fail())
        with pytest.raises(RuntimeError, match="Unconfirmed|missing"):
            analyzer.record_session(Host(), rule, sandbox_session="2026-12-24", rms_ids=[1, 2])
    assert calls == ([dict(strategy_id=2, mode="sandbox")] if case in ("start", "partial") else [])
