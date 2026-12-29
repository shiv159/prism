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


@pytest.mark.parametrize("plugin", [False, True])
def test_export_receipts_and_checksum(api, tmp_path, monkeypatch, plugin):
    identity, folder = saved_run(tmp_path)
    if plugin:
        (folder / "plugins").mkdir()

    def fake_cli(root, args, log):
        assert ("--plugins" in args) == plugin
        assert args[args.index("--purpose") + 1] == "analyzer"
        target = args[args.index("--out") + 1]
        target.mkdir(parents=True)
        script = target / "ema.py"
        script.write_bytes(b"# Analyzer")
        receipt = {"sha256": digest(script), "orders_enabled": False, "live_enabled": False}
        if plugin:
            receipt["script"] = script.name
        publish(target / "release.json", receipt)
        return 0

    monkeypatch.setattr(service, "cli", fake_cli)
    response = api.post("/api/v1/exports", json={"run": identity})
    assert response.status_code == 202
    info = response.json()["result"]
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
