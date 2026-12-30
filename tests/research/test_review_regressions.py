"""Adversarial regression tests covering independent review findings."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from uuid import uuid4

import duckdb
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from prism.backtest.fills import option_fill_price
from prism.data.contract_planner import expected_sessions, prepare_dataset
from prism.data.downloader import downloaded_coverage
from research import experiments, service
from research.data import create_snapshot, digest, publish


@pytest.mark.parametrize(
    ("price", "tick", "slip", "buy"),
    [
        (0.0, 0.05, 2, True),
        (-1.0, 0.05, 2, True),
        (float("nan"), 0.05, 2, True),
        (float("inf"), 0.05, 2, False),
        (100.0, 0.0, 2, True),
        (100.0, -0.05, 2, False),
        (100.0, float("nan"), 2, True),
        (100.0, 0.05, -1, True),
        (100.0, 0.05, True, True),
        (100.0, 0.05, 1.5, False),
    ],
)
def test_option_fill_price_rejects_invalid_inputs(price, tick, slip, buy):
    with pytest.raises(ValueError):
        option_fill_price(price, tick, slip, buy=buy)


@pytest.fixture
def partial_market(tmp_path):
    days = expected_sessions(date(2026, 3, 2), date(2026, 3, 4))
    assert list(days) == ["2026-03-02", "2026-03-04"]
    spot_rows = [
        {"underlying": "NIFTY", "ts": ts, "open": 25000.0, "high": 25010.0, "low": 24990.0, "close": 25000.0, "volume": 100.0}
        for grid in days.values()
        for ts in grid
    ]
    # Provide full options for 2026-03-02 (missing 09:15..09:18 to also verify raw gap reporting),
    # and ZERO options for 2026-03-04.
    day1_ts = list(days["2026-03-02"])[4:]
    opt_rows = [
        {
            "underlying": "NIFTY",
            "expiry_flag": "WEEK",
            "expiry_code": 1,
            "rel_strike": 0,
            "opt_type": "CE",
            "ts": ts,
            "strike": 25000.0,
            "spot": 25000.0,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 10.0,
            "iv": 20.0,
            "oi": 100.0,
        }
        for ts in day1_ts
    ]
    spot_df = pd.DataFrame(spot_rows)
    opt_df = pd.DataFrame(opt_rows)
    db_path = tmp_path / "partial.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT * FROM spot_df")
        con.execute("CREATE TABLE opt_rolling_1m AS SELECT * FROM opt_df")

    reg = tmp_path / "reg.csv"
    reg.write_text(
        "session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref\n"
        "2026-03-02,NIFTY,WEEK,1,2026-03-05,VERIFIED,nse_bhavcopy,ref1\n"
        "2026-03-04,NIFTY,WEEK,1,2026-03-05,VERIFIED,nse_bhavcopy,ref2\n",
        encoding="utf-8",
    )
    terms = tmp_path / "terms.csv"
    terms.write_text(
        "session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref\n"
        "2026-03-02,NIFTY,2026-03-05,25000,CE,65,0.05,50,ref1\n"
        "2026-03-04,NIFTY,2026-03-05,25000,CE,65,0.05,50,ref2\n",
        encoding="utf-8",
    )
    return db_path, reg, terms


def test_python_experiment_prepares_and_replays_frozen_source(tmp_path, partial_market):
    dataset = create_snapshot(tmp_path, *partial_market)
    folder = tmp_path / "experiment"
    result = experiments.experiment(tmp_path, folder, {
        "run": {"dataset": dataset, "strategy": "orb_nifty_1m",
                "start": "2026-03-02", "end": "2026-03-02"},
        "grid": {"range_minutes": [10]},
        "weights": {"net_pnl": 100}, "minimum_trades": 0,
        "maximum_drawdown": 25, "walk_forward": False,
    }, lambda _: None)
    trial = folder / "training" / "variant-000"
    assert result["ranked"][0]["verified"] is True, (trial / "run.log").read_text()
    assert service.read(trial / "prepared" / "manifest.json")["plugin_evidence"] is True
    assert service.read(trial / "output" / "plugin.json")["metadata"]["strategy"]["id"] == "orb_nifty_1m"
    assert service.declaration((trial / "plugins" / "orb_nifty_1m.py").read_text())[1] == {"range_minutes": 10}
    assert "strategies:" not in (trial / "execution.yaml").read_text()


def test_prepare_plugin_evidence_fails_closed_on_missing_session_options(tmp_path, partial_market):
    db_path, reg, terms = partial_market
    out = tmp_path / "prep"
    rc, manifest = prepare_dataset(
        database=db_path,
        start_date="2026-03-02",
        end_date="2026-03-04",
        config_path=Path("config/execution.yaml"),
        out_dir=out,
        expiry_registry_path=reg,
        contract_terms_path=terms,
    )
    cov = json.loads((out / "coverage.json").read_text(encoding="utf-8"))
    assert rc == 1
    assert manifest["status"] == "INCOMPLETE_EVIDENCE"
    assert not manifest["evidence_complete"]
    assert "missing_options" in cov["session_issues"]["2026-03-04"]
    gaps = cov["raw_option_gaps"]
    assert gaps["series_with_minute_gaps"] == 1
    assert gaps["total_missing_minutes"] == 4
    assert gaps["examples"][0]["day"] == "2026-03-02"
    assert gaps["examples"][0]["missing_sample"] == ["09:15", "09:16", "09:17", "09:18"]


def test_prepare_dataset_handles_missing_index_table_fail_closed(tmp_path):
    db_path = tmp_path / "empty.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE unrelated (x INT)")
    reg = tmp_path / "reg.csv"
    reg.write_text(
        "session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref\n"
        "2026-03-02,NIFTY,WEEK,1,2026-03-05,VERIFIED,nse_bhavcopy,ref1\n",
        encoding="utf-8",
    )
    terms = tmp_path / "terms.csv"
    terms.write_text(
        "session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref\n"
        "2026-03-02,NIFTY,2026-03-05,25000,CE,65,0.05,50,ref1\n",
        encoding="utf-8",
    )
    out = tmp_path / "prep"
    rc, manifest = prepare_dataset(
        database=db_path,
        start_date="2026-03-02",
        end_date="2026-03-02",
        config_path=Path("config/execution.yaml"),
        out_dir=out,
        expiry_registry_path=reg,
        contract_terms_path=terms,
    )
    cov = json.loads((out / "coverage.json").read_text(encoding="utf-8"))
    assert rc == 1
    assert manifest["status"] == "INCOMPLETE_EVIDENCE"
    assert "missing_or_invalid_spot_grid" in cov["session_issues"]["2026-03-02"]


def test_downloaded_coverage_handles_missing_tables_and_excluded_special_session(tmp_path, monkeypatch):
    db_path = tmp_path / "empty.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE meta (k VARCHAR)")
    cov = downloaded_coverage(db_path, "2026-03-25", "2026-03-25", 0)
    # 1 spot + 2 flags * 2 sides * 1 strike = 5 missing series
    assert cov["series_checked"] == 5
    assert cov["series_with_minute_gaps"] == 5
    assert all(ex["observed_minutes"] == 0 for ex in cov["examples"])

    monkeypatch.setenv("PRISM_RESEARCH_EXCLUDE_SPECIAL", "1")
    cov_special = downloaded_coverage(db_path, "2024-03-02", "2024-03-02", 0)
    assert cov_special["series_checked"] == 0
    assert cov_special["series_with_minute_gaps"] == 0


def test_export_rejects_incomplete_evidence(tmp_path):
    publish(tmp_path / "finished.json", {"status": "incomplete"})
    with pytest.raises(ValueError, match="incomplete evidence"):
        service.export_run(tmp_path, tmp_path, tmp_path / "out")


def test_experiment_validates_inputs_before_running_and_handles_depleted_capital(tmp_path, monkeypatch):
    calls = []

    def fail_if_called(*args, **kwargs):
        calls.append(args)
        raise AssertionError("run_backtest should not execute for invalid experiment config")

    monkeypatch.setattr(experiments, "run_backtest", fail_if_called)
    bad_req = {
        "run": {"start": "2026-03-02", "end": "2026-03-02"},
        "grid": {},
        "weights": {"bogus": 1},
        "minimum_trades": 1,
        "maximum_drawdown": 25,
        "walk_forward": False,
        "open_holdout": False,
    }
    with pytest.raises(ValueError, match="Unknown score metric"):
        experiments.experiment(tmp_path, tmp_path / "bad-weights", bad_req, lambda _: None)
    assert calls == []

    # Depleted forward cash must fail closed cleanly rather than crashing in fold 2.
    def deplete_run(root, folder, spec, *, capital, frozen=None):
        calls.append((folder.parent.name, folder.name, capital))
        assert frozen is not None
        return {"status": "complete"}

    def deplete_metrics(folder, result, stress, spec, capital):
        pnl = -50000.0 if folder.parent.name == "fold-0" and folder.name == "forward" else 100.0
        return {"id": folder.name, "parameters": {}, "verified": True, "drawdown": 0, "net_pnl": pnl, "trades": 2}

    monkeypatch.setattr(experiments, "snapshot_strategy", lambda dst, ident: dst)
    monkeypatch.setattr(experiments, "materialize_variant", lambda src, dst, ident, params: dst)
    monkeypatch.setattr(experiments, "run_backtest", deplete_run)
    monkeypatch.setattr(experiments, "metrics", deplete_metrics)
    wf_req = {
        "run": {"strategy": "demo", "start": "2021-01-01", "end": "2025-12-31"},
        "grid": {},
        "weights": {"net_pnl": 1},
        "minimum_trades": 1,
        "maximum_drawdown": 25,
        "walk_forward": True,
        "open_holdout": True,
    }
    result = experiments.experiment(tmp_path, tmp_path / "depleted", wf_req, lambda _: None)
    assert result["status"] == "incomplete"
    assert result["holdout"] == "sealed"
    assert result["folds"][0]["closing_cash"] == 0.0
    assert result["folds"][1]["status"] == "skipped"
    assert result["folds"][1]["reason"] == "non_positive_capital"


def test_api_progress_cleared_download_coverage_comparison_and_script_name(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_RESEARCH_DIR", str(tmp_path))
    for subdir in ("jobs", "runs", "snapshots", "staging", "releases"):
        (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
    from api import app as web

    monkeypatch.setattr(web, "ROOT", tmp_path)
    monkeypatch.setattr(web, "EXPIRY", tmp_path / "expiry.csv")
    monkeypatch.setattr(web, "TERMS", tmp_path / "terms.csv")

    # Test enqueue terminal progress is no longer stuck on mid-run message.
    class SyncPool:
        def submit(self, fn):
            fn()

    monkeypatch.setattr(web, "pool", SyncPool())

    def dummy_run(root, folder, spec, *, checkpoint):
        checkpoint("Replaying the prepared strategy")
        return {"status": "complete", "run": folder.name}

    monkeypatch.setattr(web, "run_backtest", dummy_run)
    monkeypatch.setattr(web, "snapshot", lambda root, ds: {"id": ds, "files": {"terms": "abcd1234.csv"}, "months": ["2026-03"]})
    with TestClient(web.app) as client:
        ds = "a" * 64
        resp = client.post(
            "/api/v1/backtests",
            json={"strategy": "ema_tunable", "dataset": ds, "start": "2026-03-02", "end": "2026-03-02"},
        )
        assert resp.status_code == 202
        job_id = resp.json()["id"]
        job_state = client.get(f"/api/v1/jobs/{job_id}").json()
        assert job_state["status"] == "complete"
        assert job_state["progress"] == "Complete"

        # Invalid experiment strategy / weights / walk-forward span rejected with 422 upfront.
        assert client.post(
            "/api/v1/experiments",
            json={
                "run": {"strategy": "nonexistent", "dataset": ds, "start": "2026-03-02", "end": "2026-03-02"},
                "grid": {},
                "weights": {"net_pnl": 1},
            },
        ).status_code == 422
        assert client.post(
            "/api/v1/experiments",
            json={
                "run": {"strategy": "ema_tunable", "dataset": ds, "start": "2026-03-02", "end": "2026-03-02"},
                "grid": {},
                "weights": {"bogus": 1},
            },
        ).status_code == 422
        assert client.post(
            "/api/v1/experiments",
            json={
                "run": {"strategy": "ema_tunable", "dataset": ds, "start": "2026-03-02", "end": "2026-03-02"},
                "grid": {},
                "weights": {"net_pnl": 1},
                "walk_forward": True,
            },
        ).status_code == 422

        # Download job populates download_coverage.
        monkeypatch.setattr(web, "cli", lambda *args, **kwargs: 0)
        monkeypatch.setattr(web, "create_snapshot", lambda *args, **kwargs: ds)
        from prism.data import downloader

        monkeypatch.setattr(downloader, "plan_download_windows", lambda s, e: [(s, e)])
        monkeypatch.setattr(
            downloader,
            "downloaded_coverage",
            lambda *args, research: (
                {"series_checked": 5, "series_with_minute_gaps": 2, "examples": []}
                if research else pytest.fail("Dashboard must request research coverage")
            ),
        )
        dl_resp = client.post("/api/v1/downloads", json={"start": "2026-03-25", "end": "2026-03-25", "band": 0})
        assert dl_resp.status_code == 202
        dl_job = client.get(f"/api/v1/jobs/{dl_resp.json()['id']}").json()
        assert dl_job["result"]["download_coverage"] == {
            "series_checked": 5,
            "series_with_minute_gaps": 2,
            "examples": [],
        }

        # Script download rejects filename mismatch against receipt["script"].
        rel_id = uuid4().hex
        rel_dir = tmp_path / "releases" / rel_id
        rel_dir.mkdir(parents=True)
        renamed = rel_dir / "renamed.py"
        renamed.write_bytes(b"# Analyzer")
        publish(
            rel_dir / "release.json",
            {"script": "expected.py", "sha256": digest(renamed), "orders_enabled": False, "live_enabled": False},
        )
        assert client.get(f"/api/v1/exports/{rel_id}/script").status_code == 422

        # Comparison rejects mixing archived and Python runs or mismatched special_sessions.
        r1, r2, r3 = uuid4().hex, uuid4().hex, uuid4().hex
        for rid, comp, special in (
            (r1, {"strategies": {"ema_nifty_1m": {}}}, {}),
            (r2, {"strategy": "ema_cross", "net_pnl": 100.0}, {}),
            (r3, {"strategies": {"orb_nifty_1m": {}}}, {"2024-03-02": {"entry_until": "10:00", "exit_at": "10:05", "square_off_cutoff": "10:10"}}),
        ):
            rdir = tmp_path / "runs" / rid
            rdir.mkdir(parents=True)
            publish(rdir / "request.json", {"strategy": "ema_nifty_1m", "dataset": ds, "start": "2026-03-02", "end": "2026-03-02", "special_sessions": special})
            publish(rdir / "finished.json", {"status": "complete", "comparison": comp})
        assert client.post("/api/v1/comparisons", json=[r1, r2]).status_code == 422
        assert client.post("/api/v1/comparisons", json=[r1, r3]).status_code == 422


def test_comparisons_enforce_and_disclose_capital_and_slippage(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_RESEARCH_DIR", str(tmp_path))
    for subdir in ("jobs", "runs", "snapshots", "staging", "releases"):
        (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
    from api import app as web

    monkeypatch.setattr(web, "ROOT", tmp_path)
    ds = "b" * 64

    def seed_run(strategy, *, kind="archived", capital=50000, slippage=2, include_meta=True):
        rid = uuid4().hex
        rdir = tmp_path / "runs" / rid
        (rdir / "output").mkdir(parents=True)
        publish(
            rdir / "request.json",
            {"strategy": strategy, "dataset": ds, "start": "2026-03-02", "end": "2026-03-02", "special_sessions": {}},
        )
        if kind == "archived":
            comp = {"strategies": {strategy: {"metadata": {"capital": capital, "slippage_ticks": slippage}}}} if include_meta else {"strategies": {strategy: {}}}
            if include_meta:
                publish(rdir / "output" / "manifest.json", {"capital": capital, "slippage_ticks": slippage})
        else:
            comp = {"strategy": strategy, "net_pnl": 100.0}
            if include_meta:
                publish(rdir / "output" / "prepared.json", {"capital": capital, "execution": {"slippage_ticks": slippage}})
        publish(rdir / "finished.json", {"status": "complete", "comparison": comp})
        return rid

    with TestClient(web.app) as client:
        y_ok1 = seed_run("ema_nifty_1m", capital=50000, slippage=2)
        y_ok2 = seed_run("orb_nifty_1m", capital=50000.0, slippage=2)
        y_cap = seed_run("orb_nifty_1m", capital=100000, slippage=2)
        y_slip = seed_run("orb_nifty_1m", capital=50000, slippage=4)
        y_miss = seed_run("orb_nifty_1m", include_meta=False)
        y_bool = seed_run("orb_nifty_1m", capital=True, slippage=2)
        p_ok1 = seed_run("ema_cross", kind="python", capital=50000, slippage=2)
        p_ok2 = seed_run("momentum", kind="python", capital=50000, slippage=2)
        p_slip = seed_run("momentum", kind="python", capital=50000, slippage=3)

        ok = client.post("/api/v1/comparisons", json=[y_ok1, y_ok2])
        assert ok.status_code == 200
        assert [(item["capital"], item["slippage_ticks"]) for item in ok.json()] == [(50000.0, 2), (50000.0, 2)]

        ok_py = client.post("/api/v1/comparisons", json=[p_ok1, p_ok2])
        assert ok_py.status_code == 200
        assert [(item["capital"], item["slippage_ticks"]) for item in ok_py.json()] == [(50000.0, 2), (50000.0, 2)]

        resp_cap = client.post("/api/v1/comparisons", json=[y_ok1, y_cap])
        assert resp_cap.status_code == 422
        assert "capital" in resp_cap.json()["detail"].lower()
        assert "50000" in resp_cap.json()["detail"] and "100000" in resp_cap.json()["detail"]

        resp_slip = client.post("/api/v1/comparisons", json=[y_ok1, y_slip])
        assert resp_slip.status_code == 422
        assert "slippage" in resp_slip.json()["detail"].lower()
        assert "2" in resp_slip.json()["detail"] and "4" in resp_slip.json()["detail"]

        assert client.post("/api/v1/comparisons", json=[y_ok1, y_miss]).status_code == 422
        assert client.post("/api/v1/comparisons", json=[y_ok1, y_bool]).status_code == 422
        assert client.post("/api/v1/comparisons", json=[p_ok1, p_slip]).status_code == 422

        # Single-run detail exposes validated settings for UI disclosure.
        assert client.get(f"/api/v1/runs/{y_ok1}").json()["settings"] == {"capital": 50000.0, "slippage_ticks": 2}
        assert client.get(f"/api/v1/runs/{p_ok1}").json()["settings"] == {"capital": 50000.0, "slippage_ticks": 2}
        assert "settings" not in client.get(f"/api/v1/runs/{y_miss}").json()


def test_extended_option_session_uses_regular_overlap(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_RESEARCH_EXCLUDE_SPECIAL", "1")
    excluded = []
    grids = expected_sessions(date(2026, 8, 3), date(2026, 8, 3), excluded=excluded)
    grid = grids["2026-08-03"]
    from prism.core.decisions import ts_to_ist_time

    assert len(grid) == 375
    assert ts_to_ist_time(grid.start).isoformat() == "09:15:00"
    assert ts_to_ist_time(grid.stop).isoformat() == "15:30:00"
    assert excluded == []

    db_path = tmp_path / "empty.duckdb"
    duckdb.connect(str(db_path)).close()
    monkeypatch.delenv("PRISM_RESEARCH_EXCLUDE_SPECIAL")
    coverage = downloaded_coverage(db_path, "2026-08-03", "2026-08-03", 0, research=True)
    assert coverage["series_checked"] == coverage["series_with_minute_gaps"] == 5
    assert {row["missing_minutes"] for row in coverage["examples"]} == {375}
    special = downloaded_coverage(db_path, "2024-03-02", "2024-03-02", 0, research=True)
    assert special["series_checked"] == 0


def test_evening_session_cutoffs_prepare_and_replay_python(tmp_path, monkeypatch):
    from prism.core.decisions import ts_to_ist_time, validate_cutoffs

    day = "2024-11-01"
    policy = {day: {"entry_until": "18:30", "exit_at": "18:40", "square_off_cutoff": "18:45"}}
    monkeypatch.setenv("PRISM_RESEARCH_SPECIAL_SESSIONS", json.dumps(policy))
    grid = expected_sessions(date.fromisoformat(day), date.fromisoformat(day))[day]
    with pytest.raises(ValueError, match="15:05"):
        validate_cutoffs(**policy[day])

    expiry = "2024-11-07"
    closes = [25000.0 if i < 16 else 25010.0 for i in range(len(grid))]
    spot = pd.DataFrame({
        "underlying": "NIFTY", "ts": list(grid),
        "open": closes, "high": [p + 1 for p in closes],
        "low": [p - 1 for p in closes], "close": closes, "volume": 100.0,
    })
    option = pd.DataFrame({
        "underlying": "NIFTY", "ts": list(grid), "expiry_flag": "WEEK",
        "expiry_code": 1, "rel_strike": 0, "opt_type": "CE", "strike": 25000.0,
        "spot": closes, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "volume": 10.0, "iv": 20.0, "oi": 100.0,
    })
    source = tmp_path / "source.duckdb"
    with duckdb.connect(str(source)) as db:
        db.execute("CREATE TABLE index_1m AS SELECT * FROM spot")
        db.execute("CREATE TABLE opt_rolling_1m AS SELECT * FROM option")
    registry = tmp_path / "expiry.csv"
    registry.write_text(
        "session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref\n"
        f"{day},NIFTY,WEEK,1,{expiry},VERIFIED,nse_bhavcopy,fixture\n",
        encoding="utf-8",
    )
    terms = tmp_path / "terms.csv"
    terms.write_text(
        "session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref\n"
        f"{day},NIFTY,{expiry},25000,CE,25,0.05,50,fixture\n",
        encoding="utf-8",
    )
    dataset = create_snapshot(tmp_path, source, registry, terms)
    folder = tmp_path / "run"
    frozen = tmp_path / "frozen"
    (frozen / "plugins").mkdir(parents=True)
    (frozen / "plugins" / "evening.py").write_text(
        "STRATEGY = {'id': 'evening', 'version': '1.0'}\n"
        "RMS = {'strike': 'ATM'}\n"
        "def calculate_signals(df):\n"
        "    return 'CE' if len(df) == 17 else None\n",
        encoding="utf-8",
    )
    (frozen / "strategy.yaml").write_bytes(Path("config/execution.yaml").read_bytes() + b"\nstrategies: []\n")
    result = service.run_backtest(tmp_path, folder, {
        "dataset": dataset, "strategy": "evening", "start": day, "end": day,
        "special_sessions": policy,
    }, frozen=frozen)
    assert result["status"] == "complete", (folder / "run.log").read_text(encoding="utf-8")
    assert "strategies:" not in (folder / "execution.yaml").read_text(encoding="utf-8")
    trade, = service.trade_rows(folder)
    assert trade["reason"] == "scheduled"
    assert ts_to_ist_time(int(trade["exit_ts"])).isoformat(timespec="minutes") == policy[day]["exit_at"]
    with pytest.raises(ValueError, match="research only"):
        service.export_run(tmp_path, folder, tmp_path / "export")


def test_run_analytics_computes_pct_and_rupee_drawdown_independently():
    from research.service import closed_trade_drawdown, run_analytics
    from research.validation import trade_metrics

    # Capital 100; trades -20 (20% DD, ₹20), +220 (equity 300), -30 (10% DD, ₹30).
    t0, t1, t2, t3 = 1772423400, 1772424000, 1772424600, 1772425200
    rows = [
        {"session_date": "2026-03-02", "entry_ts": str(t0), "exit_ts": str(t1), "opt_type": "CE", "net_pnl": "-20"},
        {"session_date": "2026-03-02", "entry_ts": str(t1), "exit_ts": str(t2), "opt_type": "CE", "net_pnl": "220"},
        {"session_date": "2026-03-02", "entry_ts": str(t2), "exit_ts": str(t3), "opt_type": "PE", "net_pnl": "-30"},
    ]
    analytics = run_analytics(rows, capital=100.0)
    dd = analytics["max_closed_drawdown"]
    assert dd["pct"] == 20.0
    assert dd["rupees"] == 30.0
    assert dd["peak_ts"] == t2
    assert dd["trough_ts"] == t3
    assert dd["trough_pnl"] == 170.0
    assert dd["pct_peak_ts"] == t0
    assert dd["pct_trough_ts"] == t1

    shared = closed_trade_drawdown([(-20.0, t1), (220.0, t2), (-30.0, t3)], capital=100.0, initial_peak_ts=t0)
    assert shared["pct"] == 20.0
    assert shared["rupees"] == 30.0

    tm = trade_metrics(
        {"capital": 100.0, "trades": [("2026-03-02", -20.0), ("2026-03-02", 220.0), ("2026-03-02", -30.0)], "stress": None},
        {"2026-03-02"},
    )
    assert tm["drawdown"] == pytest.approx(20.0)


def test_run_analytics_includes_idle_expected_sessions_in_day_win_rate():
    from research.service import run_analytics

    rows = [
        {"session_date": "2026-03-02", "entry_ts": "1772423400", "exit_ts": "1772424000", "opt_type": "CE", "net_pnl": "100"},
    ]
    out = run_analytics(rows, capital=50000.0, expected_sessions=["2026-03-02", "2026-03-03"])
    assert out["winning_days"] == 1
    assert out["losing_days"] == 0
    assert out["flat_days"] == 1
    assert out["day_win_rate"] == 50.0
    assert len(out["daily"]) == 1

    idle_only = run_analytics([], capital=50000.0, expected_sessions=["2026-03-02", "2026-03-03"])
    assert idle_only["winning_days"] == 0
    assert idle_only["losing_days"] == 0
    assert idle_only["flat_days"] == 2
    assert idle_only["day_win_rate"] == 0.0
    assert idle_only["daily"] == []


def test_experiment_freezes_source_and_reuses_trial_files(tmp_path, monkeypatch):
    import yaml

    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "strategies").mkdir()
    strategy_id = "demo_py"
    yaml_cfg = {
        "account": {"capital": 50000},
        "execution": {"slippage_ticks": 2, "brokerage_per_order": 20},
    }
    yaml_path = project / "config" / "execution.yaml"
    yaml_path.write_text(yaml.safe_dump(yaml_cfg, sort_keys=False), encoding="utf-8")
    plugin_path = project / "strategies" / "demo_py.py"
    plugin_path.write_text(
        "STRATEGY = {'id': 'demo_py', 'version': '1.0'}\n"
        "PARAMS = {'fast': 5}\n"
        "RMS = {'strike': 'ATM', 'exit_at': '15:05'}\n"
        "def calculate_signals(df):\n"
        "    return 'original'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(service, "PROJECT", project)

    seen = []

    def fake_run(root, folder, spec, *, slippage=None, capital=None, frozen=None, **kwargs):
        assert frozen is not None, f"expected frozen directory for {folder}"
        cfg = yaml.safe_load((Path(frozen) / "execution.yaml").read_text(encoding="utf-8"))
        from research.parameters import declaration

        scripts = list((Path(frozen) / "plugins").glob("*.py"))
        assert len(scripts) == 1
        marker = scripts[0].read_text(encoding="utf-8")
        assert "original" in marker
        assert "mutated" not in marker
        assert declaration(marker)[1]["fast"] == spec["parameters"]["fast"]
        # Materialize the trial's own frozen files just like _run_backtest does.
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "execution.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        (folder / "plugins").mkdir(exist_ok=True)
        (folder / "plugins" / "demo_py.py").write_text(marker, encoding="utf-8")
        seen.append((folder.parent.name, folder.name, slippage, Path(frozen).resolve()))
        # Mutate live source after the very first trial starts.
        if len(seen) == 1:
            plugin_path.write_text(
                "STRATEGY = {'id': 'demo_py', 'version': '1.0'}\n"
                "PARAMS = {'fast': 5}\n"
                "RMS = {'strike': 'ATM', 'exit_at': '15:05'}\n"
                "def calculate_signals(df):\n"
                "    return 'mutated'\n",
                encoding="utf-8",
            )
        return {"status": "complete"}

    def fake_metrics(folder, result, stress, spec, capital):
        return {
            "id": folder.name,
            "parameters": spec.get("parameters", {}),
            "verified": True,
            "drawdown": 1.0,
            "net_pnl": 100.0 if spec.get("parameters", {}).get("fast") == 9 else 50.0,
            "trades": 2,
            "stressed_pnl": stress,
        }

    monkeypatch.setattr(experiments, "run_backtest", fake_run)
    monkeypatch.setattr(experiments, "metrics", fake_metrics)
    exp_dir = tmp_path / "exp"
    req = {
        "run": {"strategy": strategy_id, "start": "2021-01-01", "end": "2025-12-31"},
        "grid": {"fast": [5, 9]},
        "weights": {"stressed_pnl": 1},
        "minimum_trades": 1,
        "maximum_drawdown": 25,
        "walk_forward": True,
        "open_holdout": True,
    }
    outcome = experiments.experiment(tmp_path, exp_dir, req, lambda _: None)
    assert outcome["status"] == "complete"

    # Stress runs must reuse their own trained trial directory as frozen.
    stress_calls = [item for item in seen if item[1].endswith("-stress")]
    assert len(stress_calls) == 18
    for parent, name, slippage, frozen_path in stress_calls:
        assert slippage == 4
        assert frozen_path == (exp_dir / parent / name.removesuffix("-stress")).resolve()

    # Forward runs must reuse fold-n/variant-001 (fast=9 winner).
    forward_calls = [item for item in seen if item[1] == "forward"]
    assert len(forward_calls) == 8
    for parent, _, _, frozen_path in forward_calls:
        assert frozen_path == (exp_dir / parent / "variant-001").resolve()

    # Holdout run must reuse final-training/variant-001.
    holdout_calls = [item for item in seen if item[1] == "holdout"]
    assert len(holdout_calls) == 1
    assert holdout_calls[0][3] == (exp_dir / "final-training" / "variant-001").resolve()
