import json
from datetime import datetime
from zipfile import ZipFile

import pytest
from prism.app import Workspace
from prism.data import IST
from prism.maintenance import schedule
from prism.operations import restore
from prism.rehearsal import rehearsal
from test_app import call


def test_snapshot_integrity_and_isolation(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/ops")[0] == 200
    assert json.loads(call(app, "/ops/state")[1])["gate"] == "HOLD"
    (tmp_path / ".env").write_text("unrelated")
    (tmp_path / "strategies.json").write_text("{}")
    with app.market.control:
        assert call(app, "/ops/backup", {})[0] == 409
    assert call(app, "/ops/backup", dict(path="remote"))[0] == 400
    status, raw = call(app, "/ops/backup", {})
    assert status == 201
    key = json.loads(raw)["id"]
    path = tmp_path / "backups" / (key + ".zip")
    with ZipFile(path) as z:
        assert set(z.namelist()) == {"strategies.json", "manifest.json"}
    dest = tmp_path / "copy"
    assert restore(path, dest) == 1
    with pytest.raises(ValueError):
        restore(path, dest)
    with ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps({"strategies.json": "bad"}))
        z.writestr("strategies.json", "{}")
    with pytest.raises(ValueError, match="checksum"):
        restore(path, tmp_path / "failed")
    assert not (tmp_path / "failed").exists()


def test_health_and_calendar(tmp_path):
    app = Workspace(tmp_path)
    app.monitor.observe(dict(state="Stale", connections=1))
    records = tmp_path / "terminal" / ("a" * 32 + ".json")
    records.write_text('{"paper":{"status":"Unknown","pending":{}}}')
    data = json.loads(call(app, "/ops/state")[1])
    assert data["pending"] == 1
    assert any(r.get("state") == "Stale" for r in data["events"])
    assert schedule(datetime(2026, 3, 8, 10, tzinfo=IST)).endswith("2026-03-09")
    assert schedule(datetime(2026, 3, 10, 9, tzinfo=IST)).startswith("pre-open")
    assert schedule(datetime(2026, 3, 10, 15, 45, 30, tzinfo=IST)).startswith(
        "post-close"
    )


def test_rehearse_paper_and_restore(tmp_path):
    result = rehearsal(tmp_path, 1)
    row = result["sessions"][0]
    assert row["minutes"] == 375 and row["recovered"] == 1 and row["flat"]
    assert row["paper"] == row["shadow"] > 0
    assert result["real_sandbox_sessions"] == 0 and result["gate"] == "HOLD"


def test_ops_missing_paper_book_and_damaged_optimization(tmp_path):
    from prism.archive import Archive
    from contextlib import closing

    app = Workspace(tmp_path)
    session = app.desk.root / ("f" * 32 + ".json")
    session.write_text(
        json.dumps({"paper": {"status": "Synced", "confirmed": [{"id": "mock"}]}})
    )
    assert app.monitor.status(app)["pending"] == 1
    store = Archive(tmp_path / "archive")
    with closing(store.connect()) as db, db:
        db.execute("CREATE TABLE studies (key TEXT, digest TEXT, payload TEXT)")
        db.execute("INSERT INTO studies VALUES ('example','bad','{}')")
    with pytest.raises(ValueError, match="optimization"):
        app.monitor.backup(app)
    assert not list((tmp_path / "backups").glob("*.zip"))
