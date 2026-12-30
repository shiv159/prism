from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from research import service
from research.data import digest, publish


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_RESEARCH_DIR", str(tmp_path))
    from api import app as web

    monkeypatch.setattr(web, "ROOT", tmp_path)

    def immediate(operation, payload, work):
        identity = uuid4().hex
        return {"id": identity, "operation": operation, "result": work(identity, lambda _: None)}

    monkeypatch.setattr(web, "enqueue", immediate)
    with TestClient(web.app) as client:
        yield client


def saved_run(tmp_path, *, status="complete", **spec):
    identity = uuid4().hex
    folder = tmp_path / "runs" / identity
    folder.mkdir(parents=True)
    publish(folder / "finished.json", {"status": status})
    publish(folder / "request.json", {"strategy": "ema", **spec})
    return identity, folder


def test_strategy_catalog_only_lists_python_sources(api):
    rows = api.get("/api/v1/strategies").json()
    assert all(row["kind"] == "python" for row in rows)
    params = {row["id"]: row["parameters"] for row in rows}
    assert params["ema_tunable"] == {"fast": 5, "slow": 15}
    assert "ema_nifty_1m" not in params


def test_validation_profile_versions_and_bounds(api):
    profile = api.get("/api/v1/validation/profile").json()
    assert profile["version"] == 1
    assert profile["simulation"]["bootstrap"] == 5000
    profile["thresholds"]["pbo"] = [.05, .1]
    profile["simulation"]["seed"] = 51
    saved = api.post("/api/v1/validation/profile", json=profile)
    assert saved.status_code == 200
    assert saved.json()["version"] == 2
    assert api.get("/api/v1/validation/profile").json() == saved.json()
    profile["thresholds"]["pbo"] = [.3, .1]
    assert api.post("/api/v1/validation/profile", json=profile).status_code == 422
    assert api.get("/api/v1/validation/profile").json()["version"] == 2


def test_validation_report_preserves_profile_and_partial_evidence(api, tmp_path, monkeypatch):
    from research import validation_report

    identity, folder = saved_run(tmp_path)
    spec = {"strategy": "ema", "dataset": "test", "start": "2026-03-02", "end": "2026-03-02"}
    result = {"status": "complete", "coverage": {"expected_sessions": ["2026-03-02"]}}
    (folder / "execution.yaml").write_text("account: {capital: 50000}\nexecution: {slippage_ticks: 2}", encoding="utf-8")
    directory = tmp_path / "jobs" / identity
    directory.mkdir(parents=True, exist_ok=True)
    publish(directory / "job.json", {"id": identity, "operation": "backtest", "status": "complete",
                                     "request": spec, "result": result})
    monkeypatch.setattr(validation_report, "stress_tests", lambda *args: [{"scenario": "test", "pnl": 0}])
    queued = api.post(f"/api/v1/validation/{identity}/report", json={})
    assert queued.status_code == 202
    report_id = queued.json()["id"]
    report = api.get(f"/api/v1/validation/{report_id}/report").json()
    assert report["profile"]["version"] == 1
    assert report["windows"][0]["sessions"] == 1
    assert report["windows"][0]["preliminary"]
    assert report["windows"][0]["stress"][0]["pnl"] == 0


def test_archived_results_remain_readable_but_cannot_be_exported(api, tmp_path):
    identity, folder = saved_run(tmp_path)
    output = folder / "output"
    output.mkdir()
    (output / "trades.csv").write_text("exit_ts,net_pnl\n160,100\n", encoding="utf-8")
    publish(folder / "finished.json", {"status": "complete", "comparison": {"strategies": {"ema": {}}}})
    assert api.get(f"/api/v1/runs/{identity}").json()["status"] == "complete"
    assert api.get(f"/api/v1/runs/{identity}/trades").json()["rows"][0]["net_pnl"] == "100"
    assert api.post("/api/v1/exports", json={"run": identity}).status_code == 422
    (tmp_path / "jobs" / identity).mkdir(parents=True)
    publish(tmp_path / "jobs" / identity / "job.json", {
        "id": identity, "operation": "backtest", "status": "complete",
        "result": {"comparison": {"strategies": {"ema": {}}}},
    })
    assert api.post(f"/api/v1/validation/{identity}/report", json={}).status_code == 422


def test_export_receipts_and_checksum(api, tmp_path, monkeypatch):
    identity, folder = saved_run(tmp_path)
    (folder / "plugins").mkdir()
    (folder / "plugins" / "ema.py").touch()

    def fake_cli(root, args, log):
        assert args[args.index("--plugins") + 1] == folder / "plugins"
        assert args[args.index("--purpose") + 1] == "analyzer"
        target = args[args.index("--out") + 1]
        target.mkdir(parents=True)
        script = target / "ema.py"
        script.write_bytes(b"# Analyzer")
        receipt = {"sha256": digest(script), "orders_enabled": False, "live_enabled": False}
        receipt["script"] = script.name
        publish(target / "release.json", receipt)
        return 0

    monkeypatch.setattr(service, "cli", fake_cli)
    response = api.post("/api/v1/exports", json={"run": identity})
    assert response.status_code == 202
    info = response.json()["result"]
    assert info["kind"] == "python"
    assert info["script"] == "ema.py"
    assert info["permissions"] == {"orders_enabled": False, "live_enabled": False}
    url = f"/api/v1/exports/{info['export']}/script"
    assert api.get(url).content == b"# Analyzer"
    (tmp_path / "releases" / info["export"] / "ema.py").write_bytes(b"changed")
    assert api.get(url).status_code == 422


@pytest.mark.parametrize("settings", [{"selector": {"kind": "premium"}},
                                      {"special_sessions": {"2024-03-02": {}}},
                                      {"status": "incomplete"}])
def test_export_rejects_research_only_or_incomplete(api, tmp_path, settings):
    identity, _ = saved_run(tmp_path, **settings)
    assert api.post("/api/v1/exports", json={"run": identity}).status_code == 422


def test_equity_uses_all_trades_across_pages(api, tmp_path):
    identity, folder = saved_run(tmp_path)
    output = folder / "output"
    output.mkdir()
    publish(output / "result.json", {"trades": [
        {"exit_ts": i, "net_pnl": 0.1, "side": "CE"} for i in reversed(range(101))
    ]})
    route = f"/api/v1/runs/{identity}"
    assert len(api.get(route + "/trades").json()["rows"]) == 100
    assert len(api.get(route + "/trades?offset=100").json()["rows"]) == 1
    points = api.get(route + "/closed-equity").json()
    assert len(points) == 101
    assert points[-1] == {"ts": 100, "net_pnl": 10.1}


def test_research_download_rejects_order_enabled_receipt(api, tmp_path):
    identity = uuid4().hex
    target = tmp_path / "releases" / identity
    target.mkdir(parents=True)
    script = target / "ema.py"
    script.write_bytes(b"# Analyzer")
    publish(target / "release.json", {
        "sha256": digest(script), "orders_enabled": True, "live_enabled": False,
    })
    assert api.get(f"/api/v1/exports/{identity}/script").status_code == 422


def test_datasets_marks_only_snapshot_named_in_repair_receipt(api, tmp_path):
    from research.data import key

    ids = []
    for terms in ("original", "repaired"):
        files = {"terms": terms}
        identity = key(files)
        ids.append(identity)
        manifest = tmp_path / "snapshots" / identity / "snapshot.json"
        manifest.parent.mkdir(parents=True)
        publish(manifest, {"id": identity, "files": files, "months": ["2026-03"]})
    receipt = tmp_path / "evidence" / "march-repair" / "repair.json"
    receipt.parent.mkdir(parents=True)
    publish(receipt, {"dataset": ids[1], "rows": [{"strike": 24100}]})
    response = api.get("/api/v1/datasets")
    assert response.status_code == 200
    assert {item["id"]: item["repaired"] for item in response.json()} == dict(zip(ids, [False, True]))


def test_incomplete_holdout_reports_incomplete_and_allows_retry(api, tmp_path, monkeypatch):
    from api import app as web
    from research import validation_report

    def persisting_enqueue(operation, payload, work):
        identity = uuid4().hex
        folder = tmp_path / "jobs" / identity
        folder.mkdir(parents=True, exist_ok=True)
        record = {"id": identity, "operation": operation, "status": "complete",
                  "request": payload, "result": work(identity, lambda _: None)}
        publish(folder / "job.json", record)
        return record

    monkeypatch.setattr(web, "enqueue", persisting_enqueue)
    exp_id = uuid4().hex
    exp_dir = tmp_path / "runs" / exp_id
    winner_dir = exp_dir / "final-training" / "variant-000"
    winner_dir.mkdir(parents=True)
    (winner_dir / "execution.yaml").write_text("account: {capital: 50000}\nexecution: {slippage_ticks: 2}", encoding="utf-8")
    spec = {"strategy": "ema", "dataset": "a" * 64, "start": "2021-01-01", "end": "2025-12-31"}
    publish(winner_dir / "request.json", spec | {"end": "2024-12-31", "parameters": {"fast": 5}})
    publish(winner_dir / "finished.json", {"status": "complete", "coverage": {"expected_sessions": ["2024-12-31"]}})
    exp_job = {
        "id": exp_id,
        "operation": "experiment",
        "status": "complete",
        "request": {"run": spec, "weights": {"net_pnl": 1}, "minimum_trades": 1, "maximum_drawdown": 25, "walk_forward": True},
        "result": {"status": "complete", "holdout": "sealed", "final_selection": {"ranked": [{"id": "variant-000", "parameters": {"fast": 5}}]}},
    }
    exp_job_dir = tmp_path / "jobs" / exp_id
    exp_job_dir.mkdir(parents=True)
    publish(exp_job_dir / "job.json", exp_job)

    statuses = iter(["incomplete", "complete"])
    calls = []

    def fake_run(root, folder, req, *, capital=None, frozen=None, **kwargs):
        status = next(statuses)
        calls.append((folder.name, status, frozen))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "execution.yaml").write_text("account: {capital: 50000}\nexecution: {slippage_ticks: 2}", encoding="utf-8")
        return {"status": status, "coverage": {"expected_sessions": ["2025-01-02"]}}

    def fake_dev_run(root, folder, req, *, capital=None, frozen=None, **kwargs):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "execution.yaml").write_text("account: {capital: 50000}\nexecution: {slippage_ticks: 2}", encoding="utf-8")
        return {"status": "incomplete", "coverage": {"expected_sessions": ["2025-01-02"]}}

    monkeypatch.setattr(web, "run_backtest", fake_run)
    monkeypatch.setattr(validation_report, "run_backtest", fake_dev_run)
    monkeypatch.setattr(validation_report, "stress_tests", lambda *args: [{"scenario": "test", "pnl": 0}])

    first = api.post(f"/api/v1/validation/{exp_id}/holdout", json={})
    assert first.status_code == 202
    assert first.json()["result"]["status"] == "incomplete"
    assert first.json()["result"]["holdout"]["verified"] is False
    status_first = api.get(f"/api/v1/validation/{exp_id}/holdout").json()
    assert status_first["status"] == "incomplete"
    assert status_first["verified"] is False

    rep1_resp = api.post(f"/api/v1/validation/{exp_id}/report", json={})
    assert rep1_resp.status_code == 202, rep1_resp.text
    rep1_id = rep1_resp.json()["id"]
    rep1 = api.get(f"/api/v1/validation/{rep1_id}/report").json()
    assert rep1["holdout_status"] == "incomplete"
    assert rep1["holdout"]["verified"] is False

    second = api.post(f"/api/v1/validation/{exp_id}/holdout", json={})
    assert second.status_code == 202
    assert second.json()["id"] != first.json()["id"]
    assert second.json()["result"]["status"] == "complete"
    assert second.json()["result"]["holdout"]["verified"] is True
    status_second = api.get(f"/api/v1/validation/{exp_id}/holdout").json()
    assert status_second["status"] == "evaluated"
    assert status_second["verified"] is True

    rep2_resp = api.post(f"/api/v1/validation/{exp_id}/report", json={})
    assert rep2_resp.status_code == 202, rep2_resp.text
    rep2_id = rep2_resp.json()["id"]
    rep2 = api.get(f"/api/v1/validation/{rep2_id}/report").json()
    assert rep2["holdout_status"] == "evaluated"
    assert rep2["holdout"]["verified"] is True

    third = api.post(f"/api/v1/validation/{exp_id}/holdout", json={})
    assert third.status_code == 202
    assert third.json()["id"] == second.json()["id"]
    assert len(calls) == 2
    assert all(frozen == winner_dir for _, _, frozen in calls)


def test_comparisons_reject_mixed_replay_modes(api, tmp_path):
    run_a, dir_a = saved_run(tmp_path, dataset="a" * 64, start="2026-03-02", end="2026-03-02")
    run_b, dir_b = saved_run(tmp_path, dataset="a" * 64, start="2026-03-02", end="2026-03-02")
    for folder, mode in ((dir_a, "strict"), (dir_b, "rms_simulation")):
        publish(folder / "finished.json", {"status": "complete", "comparison": {"net_pnl": 0, "trades": 0, "replay_mode": mode}})
        (folder / "execution.yaml").write_text(
            f"account: {{capital: 50000}}\nexecution: {{slippage_ticks: 2, replay_mode: {mode}}}\n",
            encoding="utf-8",
        )
        out = folder / "prepared"
        out.mkdir()
        publish(out / "manifest.json", {"capital": 50000, "execution": {"slippage_ticks": 2, "replay_mode": mode}})

    resp = api.post("/api/v1/comparisons", json=[run_a, run_b])
    assert resp.status_code == 422
    assert "replay mode" in resp.json()["detail"].lower()

    publish(dir_b / "prepared" / "manifest.json", {"capital": 50000, "execution": {"slippage_ticks": 2, "replay_mode": "strict"}})
    publish(dir_b / "finished.json", {"status": "complete", "comparison": {"net_pnl": 0, "trades": 0, "replay_mode": "strict"}})
    ok = api.post("/api/v1/comparisons", json=[run_a, run_b])
    assert ok.status_code == 200
    assert [row["replay_mode"] for row in ok.json()] == ["strict", "strict"]
