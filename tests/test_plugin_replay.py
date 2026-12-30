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


def test_sessions_duckdb_duplicates_and_lowercase_opt_type(tmp_path):
    from datetime import datetime
    import duckdb
    from prism.data.contract_planner import _sha256_file, expected_sessions

    db_path = tmp_path / "market.duckdb"
    ts_list = list(expected_sessions(datetime(2026, 3, 2).date(), datetime(2026, 3, 2).date())["2026-03-02"])
    spot_df = pd.DataFrame(
        dict(
            underlying="NIFTY",
            ts=ts_list,
            open=25000.0,
            high=25010.0,
            low=24990.0,
            close=25000.0,
            volume=10.0,
        )
    )
    opt_df = pd.DataFrame(
        [
            # rel_strike=1 listed first with different oi/iv; rel_strike=0 must win.
            dict(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, rel_strike=1, opt_type=" call ", ts=ts_list[0], strike=25000.0, spot=24950.0, open=100.0, high=101.0, low=99.0, close=100.0, volume=10.0, iv=25.0, oi=999.0),
            dict(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, rel_strike=0, opt_type="CALL", ts=ts_list[0], strike=25000.0, spot=25000.0, open=100.0, high=101.0, low=99.0, close=100.0, volume=10.0, iv=21.5, oi=123.0),
            dict(underlying="NIFTY", expiry_flag="WEEK", expiry_code=1, rel_strike=0, opt_type=" put ", ts=ts_list[0], strike=25000.0, spot=25000.0, open=95.0, high=96.0, low=94.0, close=95.0, volume=8.0, iv=22.5, oi=456.0),
        ]
    )
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT * FROM spot_df")
        con.execute("CREATE TABLE opt_rolling_1m AS SELECT * FROM opt_df")
    reg_path = tmp_path / "reg.csv"
    reg_path.write_text(
        "session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref\n"
        "2026-03-02,NIFTY,WEEK,1,2026-03-03,VERIFIED,nse_bhavcopy,ref1\n"
    )
    terms_path = tmp_path / "terms.csv"
    terms_path.write_text(
        "session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref\n"
        "2026-03-02,NIFTY,2026-03-03,25000,CE,65,0.05,50,ref1\n"
        "2026-03-02,NIFTY,2026-03-03,25000,PE,65,0.05,50,ref1\n"
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            dict(
                database_path=str(db_path),
                database_sha256=_sha256_file(db_path),
                contract_terms_path=str(terms_path),
                contract_terms_sha256=_sha256_file(terms_path),
                expiry_registry_path=str(reg_path),
                expiry_registry_sha256=_sha256_file(reg_path),
                start_date="2026-03-02",
                end_date="2026-03-02",
                expected_sessions=["2026-03-02"],
            )
        )
    )
    (_, day, expiry, step, bars, options, count), = list(sim._sessions(manifest))
    assert (day, expiry, step, count, len(bars)) == ("2026-03-02", "2026-03-03", 50, 375, 375)
    assert len(options) == 2
    ce = options.loc[options["opt_type"] == "CE"].iloc[0]
    pe = options.loc[options["opt_type"] == "PE"].iloc[0]
    assert (float(ce["oi"]), float(ce["iv"])) == (123.0, 21.5)
    assert (float(pe["oi"]), float(pe["iv"])) == (456.0, 22.5)


def test_history_preserves_missing_volume_and_rejects_cross_session_dates():
    _, _, expiry, step, bars, options, _ = sample()
    vol_bars = bars.copy()
    vol_bars["volume"] = [float("nan"), float("nan"), 10.0]
    client = sim._Client(False)
    client.session(expiry, step, options)
    client.frame = vol_bars
    client.ts = int(client.frame.ts.iloc[-1])
    client.atm = 25000
    client.close = 25000.0
    assert pd.isna(client.history(interval="2m")["volume"].iloc[0])
    vol_bars_partial = bars.copy()
    vol_bars_partial["volume"] = [100.0, float("nan"), 10.0]
    client.frame = vol_bars_partial
    assert pd.isna(client.history(interval="2m")["volume"].iloc[0])
    vol_bars_valid = bars.copy()
    vol_bars_valid["volume"] = [100.0, 50.0, 10.0]
    client.frame = vol_bars_valid
    assert client.history(interval="2m")["volume"].iloc[0] == 150.0
    assert len(client.history(start_date="2026-03-02", end_date="2026-03-02")) == 3
    for start, end in [
        ("2026-03-01", "2026-03-02"),
        ("2026-03-02", "2026-03-03"),
        ("2026-03-01", "2026-03-01"),
        ("bad-date", "2026-03-02"),
    ]:
        with pytest.raises(ValueError, match="session date"):
            client.history(start_date=start, end_date=end)


@pytest.mark.parametrize("high_first", [False, True])
def test_trailing_updates_peak_before_exit_matching_openalgo(high_first):
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=40,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    bar = SimpleNamespace(open=110.0, high=115.0, low=109.0, close=112.0)
    assert p.evaluate(bar, rms, high_first, False) == (110.0, "trailing_stop")


def test_trailing_and_target_simultaneous_breach_prefers_stop():
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=40,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    # Genuine opening gap straight to target=140 breaches both clamped trail and target.
    bar = SimpleNamespace(open=140.0, high=140.0, low=100.0, close=140.0)
    assert p.evaluate(bar, rms, True, False) == (140.0, "trailing_stop")


def test_lock_profit_zero_floor_exits_at_entry():
    rms = DEFAULTS | dict(
        lock_profit=dict(mode="lock", if_profit_reaches=1000, lock_profit=0)
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p.evaluate(SimpleNamespace(open=100.0, high=109.0, low=99.0, close=105.0), rms, True, False) is None
    assert p.evaluate(SimpleNamespace(open=105.0, high=110.0, low=105.0, close=105.0), rms, True, False) is None
    assert p.evaluate(SimpleNamespace(open=105.0, high=106.0, low=100.0, close=101.0), rms, True, False) == (
        100.0,
        "lock_profit",
    )


def test_replay_warns_when_trail_y_exceeds_trail_x(monkeypatch):
    monkeypatch.setattr(sim, "_sessions", lambda path: [sample()])
    result = sim.replay(SOURCE, "manifest.json", DEFAULTS | dict(trail_x=5, trail_y=15))
    assert any("trail_y" in w for w in result["warnings"])


@pytest.mark.parametrize("high", [140.0, 145.0, 180.0])
@pytest.mark.parametrize("high_first", [False, True])
def test_intrabar_threshold_crossing_exits_at_first_steep_trail_step(high, high_first):
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=40,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    bar = SimpleNamespace(open=100.0, high=high, low=99.0, close=120.0)
    assert p.evaluate(bar, rms, high_first, False) == (110.0, "trailing_stop")


def test_intrabar_target_before_steep_trail_and_opening_gap_preserved():
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=8,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    # Target 108 triggers before steep trail boundary 110.
    assert p.evaluate(SimpleNamespace(open=100.0, high=140.0, low=99.0, close=120.0), rms, False, False) == (
        108.0,
        "target",
    )
    # Tie at target == steep trail boundary (110) prefers stop.
    rms_tie = rms | dict(target_pct=10)
    p_tie = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_tie.evaluate(SimpleNamespace(open=100.0, high=140.0, low=99.0, close=120.0), rms_tie, False, False) == (
        110.0,
        "trailing_stop",
    )
    # Genuine opening gap straight to 115 exits at 115 (not synthetic 110).
    rms_gap = rms | dict(target_pct=40)
    p_gap = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_gap.evaluate(SimpleNamespace(open=115.0, high=120.0, low=110.0, close=115.0), rms_gap, False, False) == (
        115.0,
        "trailing_stop",
    )


@pytest.mark.parametrize("high", [115.0, 135.0, 150.0])
@pytest.mark.parametrize("high_first", [False, True])
def test_opening_gap_past_first_boundary_hits_next_steep_trail_step(high, high_first):
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=40,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    bar = SimpleNamespace(open=112.0, high=high, low=111.0, close=114.0)
    assert p.evaluate(bar, rms, high_first, False) == (115.0, "trailing_stop")


@pytest.mark.parametrize(
    ("high_first", "expected_price"),
    [(False, 110.0), (True, 115.0)],
)
def test_opening_gap_path_order_between_existing_floor_and_next_step(high_first, expected_price):
    rms = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=40,
        trail_x=5,
        trail_y=15,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    bar = SimpleNamespace(open=112.0, high=135.0, low=109.0, close=120.0)
    assert p.evaluate(bar, rms, high_first, False) == (expected_price, "trailing_stop")


def test_multiple_skipped_boundaries_prior_peak_and_target_ordering():
    # entry=100, stop=80, x=5, y=8 -> k_catch=7 (s_7=135, trail=136).
    rms_multi = DEFAULTS | dict(
        stop_loss_pct=20,
        target_pct=60,
        trail_x=5,
        trail_y=8,
        overall_stop_loss=5000,
        max_daily_loss=6000,
    )
    p_open_hit = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_open_hit.evaluate(SimpleNamespace(open=135.5, high=160.0, low=135.0, close=140.0), rms_multi, True, False) == (
        135.5,
        "trailing_stop",
    )
    p_survive = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_survive.evaluate(SimpleNamespace(open=137.0, high=160.0, low=136.5, close=140.0), rms_multi, True, False) == (
        140.0,
        "trailing_stop",
    )

    # Prior bar establishes peak=114 without exiting; next bar hits s_3=115.
    rms_steep = rms_multi | dict(target_pct=40, trail_x=5, trail_y=15)
    p_prior = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_prior.evaluate(SimpleNamespace(open=112.0, high=114.0, low=111.0, close=113.0), rms_steep, False, False) is None
    assert p_prior.evaluate(SimpleNamespace(open=113.0, high=135.0, low=112.0, close=120.0), rms_steep, False, False) == (
        115.0,
        "trailing_stop",
    )

    # Target at 114 triggers before next trailing boundary 115; tie at 115 prefers stop.
    p_target = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_target.evaluate(
        SimpleNamespace(open=112.0, high=150.0, low=111.0, close=120.0),
        rms_steep | dict(target_pct=14),
        True,
        False,
    ) == (114.0, "target")
    p_tie = sim._Position((25000, "CE"), 0, 100.0, 100, 0.05, 100.0, 100.0)
    assert p_tie.evaluate(
        SimpleNamespace(open=112.0, high=150.0, low=111.0, close=120.0),
        rms_steep | dict(target_pct=15),
        True,
        False,
    ) == (115.0, "trailing_stop")


def test_entry_affordability_includes_estimated_fees(monkeypatch):
    data = sample()
    premium = 100.1 * 65
    monkeypatch.setattr(sim, "_sessions", lambda path: [data])
    data[0]["capital"] = round(premium + 1, 2)
    with pytest.raises(ValueError, match="Insufficient capital"):
        sim.replay(SOURCE, "manifest.json", DEFAULTS)

    fee = sim.option_entry_cost(100.1, 65, trade_date="2026-03-02")
    data[0]["capital"] = round(premium + fee, 2)
    result = sim.replay(SOURCE, "manifest.json", DEFAULTS)
    assert result["trades"][0]["entry_price"] == 100.10

    # The saved signal identifies the decision that actually opened this trade.
    trade = result["trades"][0]
    assert trade["decision_ts"] < trade["entry_ts"]
    assert {"ts": trade["decision_ts"], "side": trade["side"]} in result["decisions"]


def test_entry_delay_validation_and_delayed_fill(monkeypatch):
    prep, day, expiry, step, bars, options, _ = sample()
    ts3 = int(bars.ts.iat[-1]) + 60
    bars = pd.concat([bars, bars.iloc[[-1]].assign(ts=ts3)], ignore_index=True)
    options = pd.concat([options, options.iloc[[-1]].assign(ts=ts3, low=70.0, high=150.0)], ignore_index=True)
    prep["execution"]["research_entry_delay"] = 1
    data = (prep, day, expiry, step, bars, options, len(bars))
    monkeypatch.setattr(sim, "_sessions", lambda path: [data])
    result = sim.replay(SOURCE, "manifest.json", DEFAULTS)
    trade = result["trades"][0]
    assert trade["entry_ts"] == trade["decision_ts"] + 120

    for bad in (-1, True, 1.5):
        data[0]["execution"]["research_entry_delay"] = bad
        with pytest.raises(ValueError, match="non-negative integer"):
            sim.replay(SOURCE, "manifest.json", DEFAULTS)


def test_offline_sessions_rejects_trailing_garbage_after_newline():
    import io
    from prism.plugin_offline import sessions

    with pytest.raises(ValueError, match="Unexpected data after tape"):
        list(sessions(io.StringIO("[{}]\ngarbage")))
    with pytest.raises(ValueError, match="Unexpected data after tape"):
        list(sessions(io.StringIO("[]\ngarbage")))


def test_research_strike_rejects_nan_close_missing_delta_and_bool():
    from types import SimpleNamespace
    from prism.backtest.selection import research_strike

    chain = {(24000, "CE"): SimpleNamespace(close=float("nan"), delta=None, delta_ts=None, iv=20.0)}
    with pytest.raises(ValueError, match="Non-finite option close"):
        research_strike({"kind": "premium", "band": 0, "target": 100.0}, chain, 1772425260, 24000, 24000, 50, "CE", "2026-03-10")
    with pytest.raises(ValueError, match="recorded delta"):
        research_strike({"kind": "recorded_delta", "band": 0, "target": 0.5}, chain, 1772425260, 24000, 24000, 50, "CE", "2026-03-10")
    with pytest.raises(ValueError, match="real number"):
        research_strike({"kind": "premium", "band": 0, "target": True}, chain, 1772425260, 24000, 24000, 50, "CE", "2026-03-10")


MULTI_SIGNAL_SOURCE = """
STRATEGY = {"id":"multi","version":"1"}
RMS = {"max_trades_per_day": 3, "overall_stop_loss": 2000, "max_daily_loss": 10000}
PERSISTENT_STATE = {"step": 0}
def evaluate(client, df, state, now):
    step = state.get("step", 0)
    state["step"] = step + 1
    if step == 0:
        return "CE"
    if step == 2:
        return "PE"
    return None
"""


def test_rms_simulation_rejects_unaffordable_entry_and_continues(monkeypatch):
    ts = 1772423100
    bars = pd.DataFrame(
        dict(
            open=25000.0,
            high=25010.0,
            low=24990.0,
            close=25000.0,
            volume=1.0,
            ts=[ts + 60 * i for i in range(5)],
        )
    )
    options = pd.DataFrame(
        [
            # Bar 1: CE costs 200.1 * 65 = 13006.5 + fee (> 10000 capital) -> rejected.
            dict(ts=ts + 60, strike=25000, opt_type="CE", lot_size=65, tick_size=0.05,
                 open=200.0, low=199.0, high=201.0, close=200.0, oi=100, iv=20.0, volume=10.0),
            # Bar 3: PE costs 100.1 * 65 = 6506.5 + fee (<= 10000 capital) -> filled.
            dict(ts=ts + 180, strike=25000, opt_type="PE", lot_size=65, tick_size=0.05,
                 open=100.0, low=99.0, high=110.0, close=105.0, oi=100, iv=20.0, volume=10.0),
            # Bar 4: PE hits stop_loss (75.0 <= 80.08).
            dict(ts=ts + 240, strike=25000, opt_type="PE", lot_size=65, tick_size=0.05,
                 open=104.0, low=75.0, high=105.0, close=80.0, oi=100, iv=20.0, volume=10.0),
        ]
    )
    prep = dict(execution=dict(slippage_ticks=2, replay_mode="rms_simulation"), capital=10000)
    monkeypatch.setattr(sim, "_sessions", lambda path: [(prep, "2026-03-02", "2026-03-02", 50, bars, options, 5)])

    result = sim.replay(MULTI_SIGNAL_SOURCE, "manifest.json", DEFAULTS)
    assert result["replay_mode"] == "rms_simulation"
    assert len(result["rejected_entries"]) == 1
    rej = result["rejected_entries"][0]
    assert rej["decision_ts"] == ts
    assert rej["ts"] == ts + 60
    assert rej["session_date"] == "2026-03-02"
    assert rej["symbol"] == "NIFTY02MAR2625000CE"
    assert rej["reason"] == "insufficient_capital"
    assert rej["required_capital"] > rej["available_capital"] == 10000.0
    assert rej["shortfall"] == round(rej["required_capital"] - rej["available_capital"], 2)

    assert len(result["trades"]) == 1
    assert result["trades"][0]["side"] == "PE"
    summary = result["execution_summary"]
    assert summary["mode"] == "rms_simulation"
    assert summary["total_signals"] == 2
    assert summary["attempted_entries"] == 2
    assert summary["filled_entries"] == 1
    assert summary["rejected_entries"] == 1
    assert summary["entry_acceptance_pct"] == 50.0
    assert summary["max_required_capital"] == rej["required_capital"]
    assert summary["min_available_capital_on_reject"] == 10000.0
    assert summary["max_shortfall"] == rej["shortfall"]
    assert summary["peak_deployed_capital"] > 6500.0
    assert summary["max_utilization_pct"] > 65.0
    assert result["sensitivity"]["rejected_entries"] == 1
    assert any("rejected 1 unaffordable entry" in w for w in result["warnings"])

    # Strict mode remains default and aborts on the same unaffordable entry.
    prep["execution"]["replay_mode"] = "strict"
    with pytest.raises(ValueError, match="Insufficient capital"):
        sim.replay(MULTI_SIGNAL_SOURCE, "manifest.json", DEFAULTS)

    # Invalid replay_mode fails closed.
    prep["execution"]["replay_mode"] = "bogus"
    with pytest.raises(ValueError, match="replay_mode"):
        sim.replay(MULTI_SIGNAL_SOURCE, "manifest.json", DEFAULTS)
