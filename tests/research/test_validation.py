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


@pytest.mark.parametrize("changed", [False, True])
def test_export_refresh_checks_saved_trade_economics(tmp_path, monkeypatch, changed):
    from research import service
    from research.data import publish

    old = tmp_path / "saved"
    fresh = tmp_path / "fresh"
    old.mkdir()
    publish(old / "request.json", {"strategy": "ema"})
    common = {"side": "CE", "expiry": "2026-03-10", "strike": 24000, "entry_ts": 100,
              "exit_ts": 160, "qty": 65, "entry_price": 80, "exit_price": 90, "net_pnl": 600}

    def export(root, folder, target):
        if folder == old:
            raise ValueError("Source drift detected for engine")
        return {"script": "ema.py"}

    def run(root, folder, spec, *, frozen):
        assert frozen == old
        return {"status": "complete"}

    monkeypatch.setattr(service, "export_run", export)
    monkeypatch.setattr(service, "run_backtest", run)
    monkeypatch.setattr(service, "trade_rows", lambda folder: [
        common | {"net_pnl": 599 if folder == fresh and changed else 600}
    ])
    args = (tmp_path, old, tmp_path / "release", fresh, lambda _: None)
    if changed:
        with pytest.raises(ValueError, match="differs from the saved trades"):
            service.export_with_replay(*args)
    else:
        assert service.export_with_replay(*args)["script"] == "ema.py"
