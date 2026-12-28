"""Exercise hosted control flow without network access."""

from datetime import datetime
import json
import sqlite3
from unittest.mock import Mock

import pandas as pd
import pytest

from prism import plugin_host as host


DAY = datetime(2026, 12, 24, 9, 15, tzinfo=host.IST)
OPEN = int(DAY.timestamp())
SOURCE = """
STRATEGY = {"id":"example", "version":"1"}
RMS = {}
PERSISTENT_STATE = {"n":0}
def evaluate(client, df, state, now):
    state["n"] += 1
    return "PE"
"""
RMS = dict(
    strike="ITM1",
    lots=1,
    stop_loss_pct=20,
    target_pct=40,
    overall_stop_loss=2000,
    max_daily_loss=4000,
    entry_until="14:30",
    exit_at="15:05",
    max_trades_per_day=2,
    trail_x=5,
    trail_y=2,
    lock_profit=dict(mode="lock", if_profit_reaches=500, lock_profit=250),
)


@pytest.fixture
def runner(monkeypatch):
    clock = [OPEN]
    monkeypatch.setattr(host, "now", lambda: clock[0])

    def wait(delay):
        if clock[0] % 60 == 2:
            raise StopIteration
        clock[0] += delay

    monkeypatch.setattr(host, "sleep", wait)
    db = sqlite3.connect(":memory:")
    client = Mock()
    client.analyzerstatus.return_value = dict(
        status="success", data=dict(analyze_mode=True, mode="analyze")
    )
    client.history.return_value = pd.DataFrame(
        dict(open=100, high=101, low=99, close=100),
        index=pd.date_range(DAY, periods=5, freq="min"),
    )

    def status(strategy_id):
        leg = dict(
            option_type="CE" if strategy_id == 1 else "PE",
            segment="options",
            position="B",
            lots=1,
            expiry="weekly",
            strike_mode="atm",
            atm_offset="ITM1",
            risk_unit="percent",
            sl_pts=20,
            target_pts=40,
            trail=dict(x=5, y=2),
        )
        data = dict(
            id=strategy_id,
            underlying="NIFTY",
            underlying_exchange="NSE_INDEX",
            product="MIS",
            pricetype="MARKET",
            strategy_kind="batch",
            strategy_type="intraday",
            exit_time="15:05",
            scheduler=None,
            overall_sl_mtm=2000,
            overall_target_mtm=None,
            trail_sl_to_entry=False,
            lock_profit=RMS["lock_profit"],
            daily_loss_limit_inr=None,
            entry_time=None,
            live_enabled=False,
            legs=[leg],
            status="stopped",
            current_run_id=None,
        )
        return dict(status="success", data=data, run=None)

    client.strategystatus.side_effect = status
    client.strategyruns.return_value = dict(status="success", data=[])
    client.strategystart.return_value = dict(
        status="success",
        mode="sandbox",
        run_id=42,
        legs=[dict(ok=True, acknowledged=True)],
    )

    def run(ids=None, source=SOURCE, rms=RMS):
        host._session(db, "demo", client, source, rms, DAY.date(), ids)

    yield db, client, clock, run
    db.close()


def test_log_only_restart(runner):
    db, client, clock, run = runner
    for i in range(2):
        clock[0] = OPEN + i * 60
        with pytest.raises(StopIteration):
            run()
    assert db.execute("SELECT state, ts FROM checkpoint").fetchone() == (
        '{"n": 2}',
        OPEN + 60,
    )
    client.strategystart.assert_not_called()
    with pytest.raises(RuntimeError, match="Changed"):
        run(source=SOURCE + "\n")


def test_sandbox_start_requires_reconciliation(runner):
    db, client, clock, run = runner
    with pytest.raises(StopIteration):
        run([1, 2])
    client.strategystart.assert_called_once_with(strategy_id=2, mode="sandbox")
    assert db.execute("SELECT run_id, pending FROM checkpoint").fetchone() == (42, 0)
    with pytest.raises(RuntimeError, match="missing"):
        run([1, 2])
    client.strategystart.assert_called_once()


def test_unknown_response_is_never_retried(runner):
    db, client, clock, run = runner
    client.strategystart.return_value["legs"][0]["acknowledged"] = False
    for _ in range(2):
        with pytest.raises(RuntimeError, match="[Uu]nconfirmed"):
            run([1, 2])
    client.strategystart.assert_called_once()


def test_no_live_or_drift(runner):
    db, client, clock, run = runner
    with pytest.raises(RuntimeError, match="leg mismatch"):
        run([1, 2], rms=dict(RMS, trail_y=3))
    client.analyzerstatus.return_value["data"]["mode"] = "live"
    with pytest.raises(RuntimeError, match="Analyzer"):
        run([1, 2])
    client.strategystart.assert_not_called()


def test_loss_before_first_checkpoint(runner):
    db, client, clock, run = runner

    def runs(strategy_id, limit):
        row = dict(
            id=3,
            strategy_id=1,
            started_at=DAY.isoformat(),
            stopped_at=DAY.isoformat(),
            mode="sandbox",
            pnl_realized=-2001,
        )
        return dict(status="success", data=[row] if strategy_id == 1 else [])

    client.strategyruns.side_effect = runs
    with pytest.raises(StopIteration):
        run([1, 2])
    client.strategystart.assert_not_called()


def test_history_cutoff_and_gap(runner):
    raw = runner[1].history.return_value
    assert host._bars(raw, OPEN, OPEN + 60).ts.tolist() == [OPEN]
    with pytest.raises(ValueError, match="Incomplete"):
        host._bars(raw.iloc[1:], OPEN, OPEN + 120)


def test_bound_pair(monkeypatch):
    monkeypatch.setattr(host, "now", lambda: OPEN)
    host.host(SOURCE, RMS, "2026-12-23", [1, 2])
    for session, ids in [(None, [1, 2]), ("2026-12-24", [1, 1])]:
        with pytest.raises(ValueError, match="bound date"):
            host.host(SOURCE, RMS, session, ids)


def test_completed_history_only(runner):
    client = runner[1]
    reads = host._Reads(client)
    reads.frame = host._bars(client.history.return_value, OPEN, OPEN + 180)
    for symbol, exchange in [("NIFTY", "NSE_INDEX"), ("NIFTYCE", "NFO")]:
        frame = reads.history(symbol, exchange, "2m")
        assert frame.index.name == "timestamp"
        assert list(frame.index) == [DAY]
        assert len(reads.history(symbol, exchange, "1m")) == 3
        assert reads.history(symbol, exchange, "5m").empty
    client.history.assert_called_with(
        symbol="NIFTYCE",
        exchange="NFO",
        interval="1m",
        start_date="2026-12-24",
        end_date="2026-12-24",
        source="api",
    )


def test_reserve_counts_profitable_runs(runner):
    client = runner[1]

    def runs(strategy_id, limit):
        row = dict(
            id=3,
            strategy_id=1,
            started_at=DAY.isoformat(),
            stopped_at=DAY.isoformat(),
            mode="sandbox",
            pnl_realized=500,
        )
        return dict(status="success", data=[row] if strategy_id == 1 else [])

    client.strategyruns.side_effect = runs
    rms = dict(RMS, fee_reserve=100, slippage_reserve=10, max_daily_loss=2219)
    assert host._reconcile(client, [1, 2], rms, DAY.date(), None) == "daily_limit"
    rms["max_daily_loss"] += 1
    assert host._reconcile(client, [1, 2], rms, DAY.date(), None) is None


def test_sdk_reads(runner):
    client = runner[1]
    reads = host._Reads(client, [1, 2])
    reads.quotes("NIFTY", "NSE_INDEX")
    client.quotes.assert_called_once_with(symbol="NIFTY", exchange="NSE_INDEX")
    client.expiry.return_value = dict(
        status="success", data=["05-JAN-2027", "22-DEC-26", "29-DEC-26"]
    )
    reads.optionchain()
    client.optionchain.assert_called_once_with(
        underlying="NIFTY",
        exchange="NSE_INDEX",
        expiry_date="29DEC26",
        strike_count=None,
    )
    with pytest.raises(ValueError, match="bound"):
        host._Reads(client).strategyruns()
    client.strategyruns.side_effect = lambda strategy_id, limit: dict(
        status="success",
        data=[
            dict(started_at=DAY.replace(minute=15 + strategy_id).isoformat()),
            dict(started_at=DAY.replace(day=23).isoformat()),
        ],
    )
    assert [r["side"] for r in reads.strategyruns()["data"]] == ["PE", "CE"]
    assert reads.strategyruns("CE", 1)["data"][0]["side"] == "CE"
    assert reads.strategystatus()["data"]["status"] == "stopped"
    client.strategystatus.side_effect = None
    client.strategystatus.return_value = dict(status="success", run=dict(id=123))
    assert reads.strategystatus("PE") == dict(
        status="success",
        data=dict(status="running", current_run_id=123),
        run=dict(id=123, side="PE"),
    )


def test_late_sandbox_replays_only_completed_prefixes(runner, capsys):
    db, client, clock, run = runner
    clock[0] += 120
    source = SOURCE.replace("+= 1", "+= len(client.history())")
    with pytest.raises(StopIteration):
        run([1, 2], source)
    assert db.execute("SELECT state FROM checkpoint").fetchone() == ('{"n": 6}',)
    client.strategystart.assert_called_once()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["execution"] for r in rows[:2]] == ["replay", "replay"]
    assert rows[-1]["timing_ms"]["history"] >= 0


def test_vector_replay_does_not_start_old_signal(runner):
    db, client, clock, run = runner
    source = (
        SOURCE.split("def evaluate")[0]
        + """
def calculate_signals(df):
    return "PE" if len(df) == 1 else None
"""
    )
    clock[0] += 60
    with pytest.raises(StopIteration):
        run([1, 2], source)
    client.strategystart.assert_not_called()
    assert db.execute("SELECT ts FROM checkpoint").fetchone() == (OPEN + 60,)


def test_option_replay_requires_complete_prefix(runner):
    db, client, clock, run = runner
    raw = client.history.return_value
    client.history.side_effect = lambda **kw: (
        raw if kw["symbol"] == "NIFTY" else raw.drop(raw.index[1])
    )
    source = SOURCE.replace("+= 1", '+= len(client.history("NIFTYCE", "NFO"))')
    clock[0] += 120
    with pytest.raises(RuntimeError, match="historical"):
        run([1, 2], source)
    assert db.execute("SELECT * FROM checkpoint").fetchone() is None
    client.strategystart.assert_not_called()


def test_generator_restart_rebuilds_locals(runner):
    db, client, clock, run = runner
    source = (
        SOURCE.split("def evaluate")[0]
        + """
def run(ctx):
    n = 0
    while True:
        n += 1
        ctx.state["n"] = n
        yield "CE" if n == 3 else None
"""
    )
    for offset in (0, 120):
        clock[0] = OPEN + offset
        with pytest.raises(StopIteration):
            run([1, 2], source)
    assert db.execute("SELECT state FROM checkpoint").fetchone() == ('{"n": 3}',)
    client.strategystart.assert_called_once_with(strategy_id=1, mode="sandbox")


@pytest.mark.parametrize(
    "read",
    [
        "funds()",
        "quotes('NIFTY','NSE_INDEX')",
        "optionchain()",
        "positionbook()",
        "strategystatus()",
        "strategyruns()",
    ],
)
def test_unprovable_prefix_rejected_even_when_plugin_catches(runner, read):
    db, client, clock, run = runner
    clock[0] += 60
    source = SOURCE.replace(
        'return "PE"',
        f"""try:
        client.{read}
    except Exception:
        pass
    return "PE" """,
    )
    with pytest.raises(RuntimeError, match="historical"):
        run([1, 2], source)
    assert db.execute("SELECT * FROM checkpoint").fetchone() is None
    assert getattr(client, read.split("(")[0]).call_count == (
        2 if read.startswith("strategy") else 0
    )
    client.expiry.assert_not_called()
    client.strategystart.assert_not_called()


def test_late_quote_response_cannot_advance_state(runner):
    db, client, clock, run = runner

    def slow(**kwargs):
        clock[0] += 60
        return {"status": "success"}

    client.quotes.side_effect = slow
    source = SOURCE.replace(
        'return "PE"', 'client.quotes("NIFTY", "NSE_INDEX")\n    return "PE"'
    )
    with pytest.raises(RuntimeError, match="historical"):
        run([1, 2], source)
    assert db.execute("SELECT * FROM checkpoint").fetchone() is None
    client.strategystart.assert_not_called()


def test_slow_history_advances_state_without_dispatch(runner, capsys):
    db, client, clock, run = runner

    def slow(**kwargs):
        clock[0] += 60
        return client.history.return_value

    client.history.side_effect = slow
    with pytest.raises(StopIteration):
        run([1, 2])
    assert db.execute("SELECT state, pending FROM checkpoint").fetchone() == (
        '{"n": 1}',
        0,
    )
    assert json.loads(capsys.readouterr().out)["execution"] == "stale"
    client.strategystart.assert_not_called()


@pytest.mark.parametrize(
    ("volumes", "expected"),
    [
        ([float("nan"), float("nan")], None),
        ([100.0, float("nan")], None),
        ([100.0, 50.0], 150.0),
    ],
)
def test_reads_history_preserves_partial_and_full_missing_volume(
    runner, volumes, expected
):
    client = runner[1]
    reads = host._Reads(client)
    reads.frame = host._bars(client.history.return_value, OPEN, OPEN + 120)
    opt_frame = pd.DataFrame(
        dict(open=100.0, high=101.0, low=99.0, close=100.0, volume=volumes),
        index=pd.date_range(DAY, periods=2, freq="min"),
    )
    client.history.return_value = opt_frame
    got = reads.history("NIFTYCE", "NFO", "2m")["volume"].iloc[0]
    if expected is None:
        assert pd.isna(got)
    else:
        assert got == expected


def test_reads_history_rejects_cross_session_dates_before_broker_call(runner):
    client = runner[1]
    client.history.reset_mock()
    reads = host._Reads(client)
    reads.frame = host._bars(
        pd.DataFrame(
            dict(open=100, high=101, low=99, close=100),
            index=pd.date_range(DAY, periods=2, freq="min"),
        ),
        OPEN,
        OPEN + 120,
    )
    for start, end in [
        ("2026-12-23", "2026-12-24"),
        ("2026-12-24", "2026-12-25"),
        ("2026-12-23", "2026-12-23"),
        ("24-12-2026", "2026-12-24"),
    ]:
        with pytest.raises(ValueError, match="session date"):
            reads.history("NIFTYCE", "NFO", "1m", start_date=start, end_date=end)
    client.history.assert_not_called()
    # Same-day request proceeds normally.
    assert (
        len(
            reads.history(
                "NIFTY",
                "NSE_INDEX",
                "1m",
                start_date="2026-12-24",
                end_date="2026-12-24",
            )
        )
        == 2
    )


def test_fixture_rms_passes_plugin_settings():
    from prism.plugins import settings

    assert settings(RMS)["lock_profit"]["mode"] == "lock"


def test_rejects_independent_daily_loss_limit_inr(runner):
    db, client, clock, run = runner
    original = client.strategystatus.side_effect

    def with_daily_limit(strategy_id):
        reply = original(strategy_id)
        reply["data"]["daily_loss_limit_inr"] = 2000.0
        return reply

    client.strategystatus.side_effect = with_daily_limit
    with pytest.raises(RuntimeError, match="RMS configuration mismatch"):
        run([1, 2])
    client.strategystart.assert_not_called()


def test_pre_dispatch_failure_clears_pending_and_keeps_state(runner):
    db, client, clock, run = runner
    calls = {"analyzer": 0}
    ok_status = dict(status="success", data=dict(analyze_mode=True, mode="analyze"))

    def analyzer():
        calls["analyzer"] += 1
        # Fail on the final pre-dispatch check (after checkpoint commit, before strategystart).
        if calls["analyzer"] == 2:
            return dict(status="success", data=dict(analyze_mode=False, mode="live"))
        return ok_status

    client.analyzerstatus.side_effect = analyzer
    with pytest.raises(RuntimeError, match="Analyzer"):
        run([1, 2])
    client.strategystart.assert_not_called()
    assert db.execute(
        "SELECT ts, state, pending, run_id FROM checkpoint"
    ).fetchone() == (
        OPEN,
        '{"n": 1}',
        0,
        None,
    )


def test_stale_final_guard_keeps_running(runner, capsys):
    db, client, clock, run = runner

    def analyzer():
        if client.analyzerstatus.call_count == 2:
            clock[0] += 60
        return client.analyzerstatus.return_value

    client.analyzerstatus.side_effect = analyzer
    with pytest.raises(StopIteration):
        run([1, 2])
    client.strategystart.assert_not_called()
    assert db.execute("SELECT pending FROM checkpoint").fetchone() == (0,)
    assert json.loads(capsys.readouterr().out)["execution"] == "stale"


def test_log_only_midday_skips_past_reads(runner):
    db, client, clock, run = runner
    source = SOURCE.replace('return "PE"', 'client.funds()\n    return "PE"')
    for offset in (60, 180):
        clock[0] = OPEN + offset
        with pytest.raises(StopIteration):
            run(source=source)
    assert client.funds.call_count == 2
    assert db.execute("SELECT state FROM checkpoint").fetchone() == ('{"n": 2}',)


@pytest.mark.parametrize("restart", [False, True])
def test_recorded_account_reads_match_continuous_stream(runner, monkeypatch, restart):
    db, client, clock, run = runner
    source = (
        SOURCE.split("def evaluate")[0]
        + """
def run(ctx):
    total = 0
    while True:
        total += ctx.client.funds()["cash"]
        total += ctx.client.quotes("NIFTY", "NSE_INDEX")["ltp"]
        ctx.state["n"] = total
        yield "CE" if total == 33 else None
"""
    )
    client.funds.side_effect = [{"cash": 1}, {"cash": 2}]
    client.quotes.side_effect = [{"ltp": 10}, {"ltp": 20}]
    if restart:
        with pytest.raises(StopIteration):
            run([1, 2], source)
        clock[0] = OPEN + 60
    else:

        def wait(delay):
            if clock[0] >= OPEN + 120:
                raise StopIteration
            clock[0] += delay

        monkeypatch.setattr(host, "sleep", wait)
    with pytest.raises(StopIteration):
        run([1, 2], source)
    assert client.funds.call_count == client.quotes.call_count == 2
    assert db.execute("SELECT state FROM checkpoint").fetchone() == ('{"n": 33}',)
    client.strategystart.assert_called_once_with(strategy_id=1, mode="sandbox")


@pytest.mark.parametrize("payload", ["[]", '[["wrong request", "{}"]]'])
def test_restart_rejects_missing_or_mismatched_observations(runner, payload):
    db, client, clock, run = runner
    source = SOURCE.replace('return "PE"', "client.funds()\n    return None")
    client.funds.return_value = {"cash": 1}
    with pytest.raises(StopIteration):
        run([1, 2], source)
    db.execute("UPDATE plugin_observations SET payload=?", (payload,))
    clock[0] = OPEN + 60
    with pytest.raises(RuntimeError, match="historical"):
        run([1, 2], source)
    client.funds.assert_called_once()
    assert db.execute("SELECT ts FROM checkpoint").fetchone() == (OPEN,)


def test_mismatched_restart_state_rejected(runner):
    db, client, clock, run = runner
    source = SOURCE.replace('return "PE"', "return None")
    with pytest.raises(StopIteration):
        run([1, 2], source)
    db.execute("""UPDATE checkpoint SET state='{"n":99}'""")
    clock[0] = OPEN + 120
    with pytest.raises(RuntimeError, match="checkpoint state"):
        run([1, 2], source)
    assert db.execute("SELECT ts FROM checkpoint").fetchone() == (OPEN,)


def test_post_dispatch_timeout_keeps_pending_locked(runner):
    db, client, clock, run = runner
    client.strategystart.side_effect = TimeoutError("timed out")
    with pytest.raises(TimeoutError):
        run([1, 2])
    client.strategystart.assert_called_once()
    assert db.execute(
        "SELECT ts, state, pending, run_id FROM checkpoint"
    ).fetchone() == (
        OPEN,
        '{"n": 1}',
        1,
        None,
    )
    with pytest.raises(RuntimeError, match="unconfirmed"):
        run([1, 2])
    client.strategystart.assert_called_once()


def test_history_api_error_diagnostics_preserve_reason_without_secrets(runner):
    client = runner[1]
    reads = host._Reads(client)
    reads.frame = host._bars(client.history.return_value, OPEN, OPEN + 120)
    client.history.return_value = dict(
        status="error",
        error_type="no_data",
        message="No data available for apikey=secret123",
    )
    with pytest.raises(ValueError, match="NIFTYCE.*1m.*No data available") as exc:
        reads.history("NIFTYCE", "NFO", "1m")
    assert "secret123" not in str(exc.value)
    # Also verify NIFTY index error dict in _session gives diagnostic instead of IndexError/tz error.
    with pytest.raises(ValueError, match="NIFTY.*1m.*No data available"):
        runner[3]()


@pytest.mark.parametrize(
    ("raw_message", "secret"),
    [
        ("token=FAKE_TOKEN", "FAKE_TOKEN"),
        ('{"access_token":"FAKE_TOKEN"}', "FAKE_TOKEN"),
        ('{"nested":{"access_token":"FAKE_NESTED"}}', "FAKE_NESTED"),
        ("Authorization: Bearer FAKE_BEARER_TOKEN", "FAKE_BEARER_TOKEN"),
        ('password="FAKE SECRET PASS"', "FAKE SECRET PASS"),
        ("https://example.test/api?apikey=FAKE_QUERY&foo=1", "FAKE_QUERY"),
        ("X-API-Key: 'FAKE_HEADER_KEY'", "FAKE_HEADER_KEY"),
    ],
)
def test_history_error_redacts_structured_and_header_credentials(
    monkeypatch, raw_message, secret
):
    monkeypatch.setenv("OPENALGO_API_KEY", "CONFIGURED_KEY")
    msg = host._history_error(
        "NIFTYCE",
        "1m",
        dict(status="error", error_type="http_error", code=401, message=raw_message),
    )
    assert secret not in msg
    assert "http_error" in msg and "401" in msg


def test_history_error_keeps_benign_message(monkeypatch):
    monkeypatch.setenv("OPENALGO_API_KEY", "CONFIGURED_KEY")
    msg = host._history_error(
        "NIFTYCE",
        "1m",
        dict(
            status="error",
            error_type="no_data",
            message="No data available for the specified period",
        ),
    )
    assert "No data available for the specified period" in msg


def test_generated_analyzer_launcher_loads_plugin_host_and_restarts(
    monkeypatch, tmp_path
):
    import sys
    import types
    from prism.plugins import build_script, versions

    payload = dict(
        source=SOURCE,
        host_versions=versions(),
        rms=RMS,
        versions=versions(),
        python=list(sys.version_info[:2]),
        session=DAY.date().isoformat(),
        ids=None,
        tape_sha256="0" * 64,
    )
    script = build_script(payload, "analyzer")
    script_path = tmp_path / "example_v1.py"
    script_path.write_bytes(script)

    clock = [OPEN]
    monkeypatch.setenv("OPENALGO_HOST", "http://127.0.0.1:5000")
    monkeypatch.setenv("OPENALGO_API_KEY", "test-key")
    monkeypatch.setenv("STRATEGY_ID", "demo_launch")
    monkeypatch.setattr(sys, "argv", [str(script_path)])

    fake_client = Mock()
    fake_client.analyzerstatus.return_value = dict(
        status="success", data=dict(analyze_mode=True, mode="analyze")
    )
    fake_client.history.return_value = pd.DataFrame(
        dict(open=100, high=101, low=99, close=100),
        index=pd.date_range(DAY, periods=5, freq="min"),
    )
    fake_openalgo = types.ModuleType("openalgo")
    fake_openalgo.api = lambda **kwargs: fake_client
    monkeypatch.setitem(sys.modules, "openalgo", fake_openalgo)

    # Patch host home & clock inside exec'd launcher via Path.home and time.time/sleep.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("time.time", lambda: clock[0])

    def stop_on_publish(delay):
        if clock[0] % 60 == 2:
            raise StopIteration
        clock[0] += delay

    monkeypatch.setattr("time.sleep", stop_on_publish)

    ns = {"__name__": "__main__"}
    with pytest.raises(StopIteration):
        exec(compile(script, str(script_path), "exec"), ns)
    clock[0] = OPEN + 60
    with pytest.raises(StopIteration):
        exec(compile(script, str(script_path), "exec"), ns)

    with sqlite3.connect(tmp_path / ".prism" / "plugin-host.sqlite3") as db:
        row = db.execute("SELECT state, ts, pending FROM checkpoint").fetchone()
    assert row == ('{"n": 2}', OPEN + 60, 0)


def test_option_history_cache_scoped_to_completed_minute(runner):
    _, client, _, _ = runner
    reads = host._Reads(client)
    reads.frame = pd.DataFrame({"ts": [OPEN, OPEN + 60]})
    first = reads.history("NIFTY_TEST", "NFO")
    first.iloc[0, 0] = -1
    again = reads.history("NIFTY_TEST", "NFO")
    assert again.iloc[0, 0] == 100
    reads.history("NIFTY_TEST", "NFO", interval="2m")
    assert client.history.call_count == 1
    reads.frame = pd.DataFrame({"ts": [OPEN, OPEN + 60, OPEN + 120]})
    assert len(reads.history("NIFTY_TEST", "NFO")) == 3
    assert client.history.call_count == 2


def test_restart_observes_previous_run_once(runner, monkeypatch):
    db, client, clock, run = runner
    observer = Mock()
    monkeypatch.setattr(host, "monitor", observer)
    with pytest.raises(StopIteration):
        run([1, 2])
    observer.reset_mock()
    client.strategystart.return_value["run_id"] = 43
    client.strategyruns.side_effect = lambda strategy_id, limit: dict(
        status="success",
        data=[]
        if strategy_id == 1
        else [
            dict(
                id=42,
                strategy_id=2,
                started_at=datetime.fromtimestamp(OPEN + 62, host.IST).isoformat(),
                stopped_at=datetime.fromtimestamp(OPEN + 70, host.IST).isoformat(),
                mode="sandbox",
                pnl_realized=0,
            )
        ],
    )
    clock[0] = OPEN + 75
    with pytest.raises(StopIteration):
        run([1, 2])
    observer.assert_any_call(client, 2, 42)
    assert observer.call_count == 2


def test_revised_candle_cannot_rebuild_generator_locals(runner):
    _, client, clock, run = runner
    source = """
STRATEGY = {"id":"revision", "version":"1"}
RMS = {}
def run(runtime):
    first = runtime.df.close.iloc[0]
    yield None
    while True:
        yield "CE" if first > 100 else None
"""
    with pytest.raises(StopIteration):
        run([1, 2], source)
    clock[0] = OPEN + 75
    client.history.return_value.loc[DAY, "close"] = 101
    with pytest.raises(RuntimeError, match="Revised"):
        run([1, 2], source)
    client.strategystart.assert_not_called()


@pytest.mark.parametrize("revised", [True, False])
def test_revised_option_history_cannot_change_generator_locals(runner, revised):
    _, client, clock, run = runner
    spot = client.history.return_value
    option = spot.copy()
    client.history.side_effect = lambda **kw: (
        option if kw["exchange"] == "NFO" else spot
    )
    source = """
STRATEGY = {"id":"option_revision", "version":"1"}
RMS = {}
def run(runtime):
    first = runtime.client.history(symbol="TEST", exchange="NFO").close.iloc[0]
    yield None
    while True:
        yield "CE" if first > 100 else None
"""
    with pytest.raises(StopIteration):
        run([1, 2], source)
    clock[0] = OPEN + 75
    if revised:
        option.loc[DAY, "close"] = 101
    else:
        # A change outside the prefix is invisible to the earlier decision.
        option.iloc[1, option.columns.get_loc("close")] = 101
    expected = (
        pytest.raises(RuntimeError, match="Revised")
        if revised
        else pytest.raises(StopIteration)
    )
    with expected:
        run([1, 2], source)
    client.strategystart.assert_not_called()


def test_standalone_recurring_discovers_and_dispatches_inside_openalgo(runner, monkeypatch, tmp_path):
    import sys
    from prism.plugins import build_script, versions
    from prism.release_permissions import make_permissions

    _, client, clock, _ = runner
    permissions = make_permissions("example", "analyzer", None, True)
    names = permissions["rms_names"]
    client.strategylist.return_value = dict(status="success", data=[
        dict(name=name, id=i) for i, name in enumerate(names, 1)
    ])
    original_status = client.strategystatus.side_effect

    def status(strategy_id):
        result = original_status(strategy_id)
        result["data"]["name"] = names[strategy_id - 1]
        return result

    client.strategystatus.side_effect = status
    script = build_script(dict(
        permissions=permissions, source=SOURCE, rms=RMS, host_versions=versions(),
        versions=versions(), python=[3, 12], tape_sha256="0" * 64,
    ), "analyzer")
    monkeypatch.setattr("openalgo.api", lambda **kw: client)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("time.time", lambda: clock[0])
    monkeypatch.setattr("time.sleep", host.sleep)
    monkeypatch.setattr("threading.Thread.start", lambda self: None)
    monkeypatch.setattr(sys, "argv", ["export.py"])
    monkeypatch.setenv("OPENALGO_HOST", "http://127.0.0.1:5000")
    monkeypatch.setenv("OPENALGO_API_KEY", "mock")
    monkeypatch.setenv("STRATEGY_ID", "example_upload")
    with pytest.raises(StopIteration):
        exec(compile(script, "export.py", "exec"), {"__name__": "__main__"})
    client.strategylist.assert_called_once_with()
    client.strategystart.assert_called_once_with(strategy_id=2, mode="sandbox")
    with sqlite3.connect(tmp_path / ".prism" / "pairs.sqlite3") as db:
        assert db.execute("SELECT ce, pe, run_id FROM dispatches").fetchone() == (1, 2, 42)
