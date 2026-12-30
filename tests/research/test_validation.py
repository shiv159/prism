"""Regression coverage for selection diagnostics and incomplete evidence."""
import numpy as np
import pytest

from research.validation import analyze, deflated_sharpe, overfitting, reality_check


def test_pbo_reports_coverage_and_compares_shared_splits():
    days = [f"2026-03-{i:02}" for i in range(1, 25)]
    values = np.column_stack([
        np.tile([.02, -.01, .01], 8),
        np.tile([-.01, .015, .02], 8),
        np.tile([-.03, .02, .003], 8),
    ])
    trials = [{"trades": list(zip(days, column * 50000)), "stress": None, "capital": 50000}
              for column in values.T]
    settings = {"weights": {"net_pnl": 1}, "minimum_trades": 1, "maximum_drawdown": 100}
    result = overfitting(days, trials, values, settings, 4)
    assert result["weighted"]["usable"] == result["sharpe"]["usable"] == 6
    assert result["shared"]["weighted"]["total"] == 6
    unavailable = overfitting(days, trials, values, settings | {"minimum_trades": 99}, 4)
    assert unavailable["weighted"]["value"] is None
    assert unavailable["weighted"]["usable"] == 0
    assert unavailable["sharpe"]["usable"] == 6


def test_reality_check_is_deterministic_and_detects_benchmark_difference():
    rng = np.random.default_rng(5)
    values = rng.normal(.01, .005, size=(180, 4))
    first = reality_check(values, np.zeros(180), repetitions=200)
    assert first == reality_check(values, np.zeros(180), repetitions=200)
    assert first["value"] <= .05
    assert reality_check(values, np.full(180, .03), repetitions=200)["value"] > .95
    assert 0 < deflated_sharpe(values, 0)["value"] <= 1


def test_nearly_identical_trials_do_not_get_a_negative_sharpe_benchmark():
    rng = np.random.default_rng(8)
    base = rng.normal(0, .01, 100)
    paired = base + rng.normal(0, .0005, 100) + .001
    result = deflated_sharpe(np.column_stack([base, paired]), 1)
    assert 1 <= result["effective_trials"] < 2
    assert result["benchmark"] >= 0


def test_tied_variants_do_not_produce_a_passing_pbo():
    days = [f"2026-03-{i:02}" for i in range(1, 25)]
    returns = np.tile([.02, -.01, .01], 8)
    trial = {"trades": list(zip(days, returns * 50000)), "stress": None, "capital": 50000}
    settings = {"weights": {"net_pnl": 1}, "minimum_trades": 1, "maximum_drawdown": 100}
    result = overfitting(days, [trial, trial], np.column_stack([returns, returns]), settings, 4)
    assert result["weighted"]["value"] is None
    assert result["sharpe"]["value"] is None


def test_short_history_and_missing_trial_are_distinct_from_failure():
    result = analyze([{"daily_returns": None}], {})
    assert result["usable_trials"] == 0
    assert result["reason"]
    result = analyze([{"sessions": ["2026-03-02"], "daily_returns": [0]}], {})
    assert result["preliminary"]
    assert result["sessions"] == 1
    assert "pbo" not in result


def test_export_rejects_changed_python_evidence(tmp_path, monkeypatch):
    from research import service
    from research.data import publish

    publish(tmp_path / "finished.json", {"status": "complete"})
    publish(tmp_path / "request.json", {"strategy": "ema_cross"})
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "ema_cross.py").touch()

    def reject(root, args, log):
        assert args[0] == "export"
        log.write_text("Plugin, settings or runtime changed. Repeat the backtest.", encoding="utf-8")
        return 1

    monkeypatch.setattr(service, "cli", reject)
    with pytest.raises(ValueError, match="Repeat the backtest"):
        service.export_run(tmp_path, tmp_path, tmp_path / "release")


def test_shared_pbo_uses_total_block_splits_as_denominator():
    days = [f"2026-03-{i:02}" for i in range(1, 25)]
    # First variant earns high PnL with low trade count in half the splits;
    # second/third stay eligible in all splits, so shared < 6.
    v0 = np.array([.05, 0.0, 0.0, 0.0, 0.0, 0.0] * 4)
    v1 = np.tile([.01, -.005, .008], 8)
    v2 = np.tile([-.004, .012, .002], 8)
    def trades_for(col):
        return [(d, float(r * 50000)) for d, r in zip(days, col) if r != 0.0]
    trials = [{"trades": trades_for(col), "stress": None, "capital": 50000} for col in (v0, v1, v2)]
    settings = {"weights": {"net_pnl": 1}, "minimum_trades": 8, "maximum_drawdown": 100}
    result = overfitting(days, trials, np.column_stack([v0, v1, v2]), settings, 4)
    assert result["shared"]["weighted"]["total"] == 6
    assert result["shared"]["sharpe"]["total"] == 6
    assert result["shared"]["weighted"]["usable"] <= result["weighted"]["usable"]
    if result["shared"]["weighted"]["usable"] < 6:
        assert result["shared"]["weighted"]["reason"]


def test_reality_check_and_monte_carlo_reject_non_finite_values():
    from research.validation import monte_carlo

    values = np.array([[0.01, np.nan], [0.02, 0.01], [-0.01, 0.00]])
    res = reality_check(values, np.zeros(3), repetitions=100)
    assert res["value"] is None
    assert "Non-finite" in res["reason"]

    mc_bad = monte_carlo(np.array([0.01, np.nan, -0.01]), repetitions=100)
    assert mc_bad["drawdown_95"] is None

    rng = np.random.default_rng(7)
    series = rng.normal(0.001, 0.01, 120)
    mc_ok = monte_carlo(series, repetitions=600, seed=11)
    assert 0 <= mc_ok["drawdown_95"] <= 1
    assert len(mc_ok["bands"]) == 101


def test_archived_trials_skips_corrupt_receipts_and_excluded_siblings(tmp_path):
    from research.data import publish
    from research.validation_report import archived_trials

    (tmp_path / "trial-registry").mkdir()
    (tmp_path / "runs" / "sibling").mkdir(parents=True)
    anchor_dir = tmp_path / "runs" / "anchor"
    anchor_dir.mkdir(parents=True)
    sibling_dir = tmp_path / "runs" / "sibling"
    (tmp_path / "trial-registry" / "corrupt.json").write_text("{bad json", encoding="utf-8")
    req = {"strategy": "ema", "dataset": "a" * 64, "start": "2026-03-02", "end": "2026-03-02"}
    publish(tmp_path / "trial-registry" / "sibling.json", {
        "path": str(sibling_dir.resolve()), "slippage": None, "entry_delay": 0,
        "brokerage_factor": 1, "status": "complete", "request": req,
    })
    anchor = {"path": str(anchor_dir.resolve()), "request": req, "capital": 50000, "execution": {}}
    _, counts = archived_trials(tmp_path, anchor, exclude_paths={str(sibling_dir.resolve())})
    assert counts.get("complete", 0) == 0
    assert counts.get("unreadable", 0) == 1


def test_research_entry_delay_blocks_export(tmp_path):
    from types import SimpleNamespace
    import json
    from prism.plugins import artifact_digest, export as export_plugin, fingerprint
    plugin_src = "STRATEGY = {'id': 'ema', 'version': '1'}\nRMS = {}\nPERSISTENT_STATE = {}\ndef evaluate(c, d, s): return None\n"
    meta = {"id": "ema", "version": "1"}
    plugin_dir = tmp_path / "plugin_run"
    plugin_dir.mkdir()
    payloads = {
        "comparison.json": b"{}",
        "result.json": b"{}",
        "tape.json": b"[]",
        "prepared.json": json.dumps({"execution": {"research_entry_delay": 2}}).encode("utf-8"),
    }
    for fname, raw in payloads.items():
        (plugin_dir / fname).write_bytes(raw)
    record = fingerprint(plugin_src, meta) | {
        "live_enabled": False,
        "artifacts": {fname: artifact_digest(raw) for fname, raw in payloads.items()},
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="Delayed-entry simulations are research only"):
        export_plugin(SimpleNamespace(
            run=plugin_dir, strategy="ema", purpose="analyzer",
            sandbox_session=None, sandbox_recurring=False, out=tmp_path / "pout",
        ), plugin_src, meta)


def test_create_snapshot_rejects_null_timestamps(tmp_path):
    import duckdb
    from research.data import create_snapshot

    db_path = tmp_path / "market.duckdb"
    with duckdb.connect(str(db_path)) as db:
        db.execute("CREATE TABLE index_1m (ts BIGINT, open DOUBLE)")
        db.execute("INSERT INTO index_1m VALUES (NULL, 24000.0)")
        db.execute("CREATE TABLE opt_rolling_1m (ts BIGINT, open DOUBLE)")
    expiry = tmp_path / "expiry.csv"
    terms = tmp_path / "terms.csv"
    expiry.write_text("", encoding="utf-8")
    terms.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="NULL timestamp"):
        create_snapshot(tmp_path / "res", db_path, expiry, terms)


def test_benchmark_history_ignores_bool_and_corrupt_risk_free(tmp_path):
    from research.validation_report import benchmark_history

    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "risk-free-daily.json").write_text(
        '{"2026-03-02": false, "2026-03-03": 0.0002}', encoding="utf-8"
    )
    hist = benchmark_history(tmp_path, tmp_path / "missing")
    assert hist["risk_free"] == {"2026-03-03": 0.0002}

    (tmp_path / "evidence" / "risk-free-daily.json").write_text("{broken", encoding="utf-8")
    hist2 = benchmark_history(tmp_path, tmp_path / "missing")
    assert "risk_free" not in hist2


def test_archived_trials_do_not_mix_replay_modes(tmp_path):
    from research.data import publish
    from research.validation_report import archived_trials

    req = {"strategy": "ema", "dataset": "a" * 64, "start": "2026-03-02", "end": "2026-03-02"}
    anchor_dir = tmp_path / "runs" / "anchor"
    strict_dir = tmp_path / "runs" / "strict"
    rms_dir = tmp_path / "runs" / "rms"
    (tmp_path / "trial-registry").mkdir(parents=True, exist_ok=True)
    for folder, mode in ((strict_dir, "strict"), (rms_dir, "rms_simulation")):
        folder.mkdir(parents=True)
        (folder / "execution.yaml").write_text(
            f"account: {{capital: 50000}}\nexecution: {{slippage_ticks: 2, replay_mode: {mode}}}\n",
            encoding="utf-8",
        )
        publish(folder / "trial.json", {"request": req, "status": "complete", "capital": 50000, "sessions": ["2026-03-02"], "trades": [], "daily_returns": [0.0]})
        publish(tmp_path / "trial-registry" / f"{folder.name}.json", {
            "path": str(folder.resolve()), "slippage": None, "entry_delay": 0,
            "brokerage_factor": 1, "status": "complete", "request": req, "replay_mode": mode,
        })
    anchor = {
        "path": str(anchor_dir.resolve()), "request": req, "capital": 50000,
        "execution": {"slippage_ticks": 2, "replay_mode": "rms_simulation"},
        "replay_mode": "rms_simulation",
    }
    found, _ = archived_trials(tmp_path, anchor)
    assert [row["id"] for row in found] == ["rms"]


def test_risk_profile_sortino_var_cvar_and_histogram():
    from math import sqrt
    from research.validation import risk_profile

    series = np.array([0.02, -0.01, 0.03, -0.02, 0.0, 0.01])
    res = risk_profile(series)
    expected_downside = sqrt(np.mean(np.minimum(series, 0.0) ** 2))
    expected_sortino = (series.mean() / expected_downside) * sqrt(252)
    assert res["sortino"] == pytest.approx(expected_sortino)
    assert res["sortino_reason"] is None
    assert res["var_95"] == pytest.approx(np.percentile(series, 5))
    assert res["cvar_95"] <= res["var_95"]
    assert res["sessions"] == 6
    assert sum(count for _, count in res["histogram"]) == 6

    all_pos = risk_profile([0.01, 0.02, 0.005])
    assert all_pos["sortino"] is None
    assert all_pos["sortino_reason"] == "No negative daily returns"

    flat = risk_profile([0.0, 0.0, 0.0])
    assert flat["sortino"] is None
    assert sum(count for _, count in flat["histogram"]) == 3

    bad = risk_profile([0.01, float("nan"), -0.01])
    assert bad["sortino"] is None
    assert bad["var_95"] is None
    assert bad["histogram"] == []


def test_trade_shuffle_monte_carlo_preserves_final_return_and_bounds():
    from research.validation import trade_shuffle_monte_carlo

    # Alternating wins/losses have low sequential DD, while clustered losses spike DD.
    pnls = [1500.0, -1000.0] * 12
    res = trade_shuffle_monte_carlo(pnls, 50000.0, repetitions=1000, seed=7)
    assert res["reason"] is None
    assert res["trades"] == 24
    assert res["repetitions"] == 1000
    assert res["final_return"] == pytest.approx(sum(pnls) / 50000.0)
    assert res["drawdown_95"] >= res["drawdown_50"]
    assert res["drawdown_worst"] >= res["drawdown_95"]
    assert res["drawdown_worst"] > res["backtest_drawdown"]
    assert res["worst_5_multiple"] == pytest.approx(res["drawdown_95"] / res["backtest_drawdown"])
    assert res["worst_case_multiple"] == pytest.approx(res["drawdown_worst"] / res["backtest_drawdown"])
    assert sum(count for _, count in res["histogram"]) == 1000

    # All-positive trades: backtest DD is 0 so multiples are None.
    wins = trade_shuffle_monte_carlo([500.0, 200.0, 300.0], 50000.0, repetitions=100, seed=1)
    assert wins["backtest_drawdown"] == 0.0
    assert wins["worst_5_multiple"] is None
    assert wins["worst_case_multiple"] is None
    assert sum(count for _, count in wins["histogram"]) == 100

    empty = trade_shuffle_monte_carlo([], 50000.0, repetitions=100)
    assert empty["backtest_drawdown"] is None
    assert empty["histogram"] == []


def test_sensitivity_profile_classifies_plateau_spike_and_unprofitable():
    from research.validation_report import sensitivity_profile

    plateau = sensitivity_profile(
        1.42,
        [{"pnl": 1200.0, "profit_factor": 1.34}, {"pnl": 1500.0, "profit_factor": 1.38}],
    )
    assert plateau["classification"] == "Plateau"
    assert plateau["profitable_neighbors"] == 2
    assert plateau["pf_retention"] == pytest.approx((1.36) / 1.42)

    spike = sensitivity_profile(
        1.50,
        [{"pnl": -400.0, "profit_factor": 0.89}, {"pnl": 900.0, "profit_factor": 1.15}],
    )
    assert spike["classification"] == "Spike"
    assert spike["min_neighbor_pf"] == pytest.approx(0.89)

    unprof = sensitivity_profile(
        0.75,
        [{"pnl": -18000.0, "profit_factor": 0.64}, {"pnl": -23000.0, "profit_factor": 0.70}],
    )
    assert unprof["classification"] == "Unprofitable"
    assert unprof["profitable_neighbors"] == 0

    none_nb = sensitivity_profile(1.40, [])
    assert none_nb["classification"] == "Insufficient"


def test_run_parameters_merges_python_defaults_and_request_overrides(tmp_path):
    from api.app import _run_parameters

    folder = tmp_path / "run"
    folder.mkdir()
    (folder / "plugins").mkdir()
    (folder / "plugins" / "ema.py").write_text(
        "PARAMS = {'fast': 5, 'slow': 15}", encoding="utf-8",
    )
    record = {"request": {"strategy": "ema_tunable", "parameters": {"fast": 9, "flag": True}}}
    assert _run_parameters(folder, record) == {"fast": 9, "slow": 15}


def test_run_analytics_aggregates_sides_daily_time_and_drawdown():
    from research.service import run_analytics

    # 2026-03-02 IST: 09:20 -> 09:35 (CE +1000), 10:15 -> 10:45 (PE -400), 13:00 -> 13:10 (CE -600)
    # 2026-03-03 IST: 09:30 -> 09:50 (CE +1500)
    rows = [
        {"session_date": "2026-03-02", "entry_ts": "1772423400", "exit_ts": "1772424300", "opt_type": "CE",
         "gross_pnl": "1060", "cost": "60", "net_pnl": "1000", "exit_reason": "target"},
        {"session_date": "2026-03-02", "entry_ts": "1772426700", "exit_ts": "1772428500", "opt_type": "PE",
         "gross_pnl": "-340", "cost": "60", "net_pnl": "-400", "exit_reason": "stop"},
        {"session_date": "2026-03-02", "entry_ts": "1772436600", "exit_ts": "1772437200", "opt_type": "CE",
         "gross_pnl": "-540", "cost": "60", "net_pnl": "-600", "exit_reason": "stop"},
        {"session_date": "2026-03-03", "entry_ts": "1772510400", "exit_ts": "1772511600", "opt_type": "CE",
         "gross_pnl": "1560", "cost": "60", "net_pnl": "1500", "exit_reason": "target"},
    ]
    out = run_analytics(rows, capital=50000.0, expected_sessions=["2026-03-02", "2026-03-03", "2026-03-04"])
    assert out["trades"] == 4
    assert out["wins"] == 2 and out["losses"] == 2
    assert out["net_pnl"] == 1500.0
    assert out["gross_pnl"] == 1740.0
    assert out["total_cost"] == 240.0
    assert out["expectancy"] == 375.0
    assert out["profit_factor"] == 2.5
    assert out["avg_win"] == 1250.0 and out["avg_loss"] == -500.0
    assert out["median_win"] == 1250.0 and out["median_loss"] == -500.0
    assert out["win_loss_ratio"] == 2.5
    assert out["max_win_streak"] == 1 and out["max_loss_streak"] == 2
    assert out["day_win_rate"] == 33.33
    assert out["winning_days"] == 1 and out["losing_days"] == 0 and out["flat_days"] == 2
    assert out["expected_sessions"] == ["2026-03-02", "2026-03-03", "2026-03-04"]
    assert len(out["daily"]) == 2
    assert out["daily"][0]["net_pnl"] == 0.0 and out["daily"][0]["trades"] == 3
    assert out["breakdown"]["ce"]["trades"] == 3 and out["breakdown"]["ce"]["net_pnl"] == 1900.0
    assert out["breakdown"]["pe"]["trades"] == 1 and out["breakdown"]["pe"]["profit_factor"] == 0.0
    assert out["time_of_day"][0]["entry_label"] == "09:20"
    assert out["max_closed_drawdown"]["rupees"] == 1000.0
    assert out["max_closed_drawdown"]["pct"] == round(100.0 * 1000.0 / 51000.0, 4)


def test_run_analytics_handles_empty_and_zero_loss_trades():
    from research.service import run_analytics

    empty = run_analytics([], capital=50000.0)
    assert empty["trades"] == 0
    assert empty["profit_factor"] is None
    assert empty["expectancy"] is None
    assert empty["daily"] == []
    assert empty["time_of_day"] == []
    assert empty["max_closed_drawdown"]["rupees"] == 0.0

    wins_only = run_analytics(
        [{"session_date": "2026-03-02", "entry_ts": "1772423400", "exit_ts": "1772424000", "opt_type": "CE", "net_pnl": "500"}],
        capital=50000.0,
    )
    assert wins_only["profit_factor"] is None
    assert wins_only["avg_loss"] is None
    assert wins_only["win_loss_ratio"] is None


def test_holdout_outcome_distinguishes_verified_incomplete_and_terminal_states():
    from research.experiments import holdout_outcome

    assert holdout_outcome({"status": "queued"}, "sealed") == ("queued", None)
    assert holdout_outcome({"status": "running"}, "sealed") == ("running", None)
    ok_payload = {"verified": True, "net_pnl": 100.0, "trades": 4}
    assert holdout_outcome({"status": "complete", "result": {"holdout": ok_payload}}, "sealed") == ("evaluated", ok_payload)
    bad_payload = {"verified": False, "net_pnl": 0.0, "trades": 0}
    assert holdout_outcome({"status": "complete", "result": {"holdout": bad_payload}}, "sealed") == ("incomplete", bad_payload)
    assert holdout_outcome({"status": "complete", "result": {}}, "sealed") == ("incomplete", None)
    assert holdout_outcome({"status": "failed"}, "sealed") == ("failed", None)
    assert holdout_outcome({"status": "cancelled"}, "sealed") == ("cancelled", None)
    assert holdout_outcome({"status": "interrupted"}, "sealed") == ("interrupted", None)
    assert holdout_outcome(None, ok_payload) == ("evaluated", ok_payload)
    assert holdout_outcome(None, bad_payload) == ("incomplete", bad_payload)
    assert holdout_outcome(None, "sealed") == ("sealed", None)
    assert holdout_outcome(None, None) == ("unavailable", None)
