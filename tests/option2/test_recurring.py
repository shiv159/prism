from datetime import date, datetime
from unittest.mock import Mock

import pytest

from prism.app import main
from prism.rms import IST, ownership, _start


@pytest.mark.parametrize("args", [
    ["--sandbox-session", "2026-12-29"],
])
def test_recurring_mutually_exclusive(args, tmp_path, capsys):
    out = tmp_path / "release"
    with pytest.raises(SystemExit) as exc:
        main(["export", "--run", str(tmp_path), "--out", str(out),
              "--strategy", "momentum", "--sandbox-recurring", *args])
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("next_ids", [[11, 12], [12, 13]])
def test_ambiguous_start_blocks_next_day_under_replacement_upload(monkeypatch, tmp_path, next_ids):
    monkeypatch.setattr("prism.rms.Path.home", lambda: tmp_path)
    client = Mock()
    client.analyzerstatus.return_value = {
        "status": "success", "data": {"analyze_mode": True, "mode": "analyze"}
    }
    client.strategystart.side_effect = TimeoutError
    ids = [11, 12]
    close = int(datetime(2026, 12, 24, 9, 16, tzinfo=IST).timestamp())
    with ownership(ids, date(2026, 12, 24), "plugin:old") as db:
        with pytest.raises(TimeoutError):
            _start(client, 11, close, clock=lambda: close + 2, journal=(db, ids))
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        with ownership(next_ids, date(2026, 12, 28), "plugin:new"):
            pytest.fail("Unconfirmed dispatch did not block ownership")
    client.strategystart.assert_called_once()



def test_recurring_plugin_authorizes_two_trading_dates(monkeypatch, tmp_path):
    from prism import plugin_host

    dates = [date(2026, 12, 24), date(2026, 12, 28)]
    client = Mock()
    client.analyzerstatus.return_value = {
        "status": "success", "data": {"analyze_mode": True, "mode": "analyze"}
    }
    monkeypatch.setattr("openalgo.api", lambda **kwargs: client)
    monkeypatch.setattr("prism.rms.Path.home", lambda: tmp_path)
    monkeypatch.setenv("OPENALGO_HOST", "http://127.0.0.1:5000")
    monkeypatch.setenv("OPENALGO_API_KEY", "mock")
    monkeypatch.setenv("STRATEGY_ID", "momentum_cloud")
    monkeypatch.setattr(plugin_host, "reconcile", Mock(return_value=None))
    names = ["Prism_momentum_CE", "Prism_momentum_PE"]
    client.strategylist.return_value = dict(status="success", data=[
        dict(name=name, id=i) for i, name in enumerate(names, 1)
    ])
    seen = []

    def evaluate(db, name, sdk, source, settings, day, ids, *, journal, rms_names):
        assert journal[1] == ids == [1, 2]
        assert rms_names == names
        seen.append(day)

    monkeypatch.setattr(plugin_host, "_session", evaluate)
    for day in dates:
        timestamp = datetime(day.year, day.month, day.day, 9, 14, tzinfo=IST).timestamp()
        monkeypatch.setattr(plugin_host, "now", lambda: timestamp)
        plugin_host.host("source", {}, rms_names=names, sandbox_mode="recurring")
    assert seen == dates
    client.strategylist.return_value["data"][0]["id"] = 3
    with pytest.raises(RuntimeError, match="identity changed"):
        plugin_host.host("source", {}, rms_names=names, sandbox_mode="recurring")
    assert seen == dates


@pytest.mark.parametrize("changes", [
    {"purpose": "offline", "offline_only": True},
    {"live_enabled": True},
    {"orders_enabled": 1},
    {"rms_ids": [1, True]},
    {"rms_ids": [1, 1]},
    {"sandbox_session": "2026-12-24"},
])
def test_recurring_release_permissions_fail_closed(changes):
    from prism.release_permissions import release_permissions

    permissions = dict(purpose="analyzer", sandbox_mode="recurring", sandbox_session=None,
                       rms_ids=[1, 2], orders_enabled=True, live_enabled=False, offline_only=False)
    with pytest.raises(ValueError):
        release_permissions(permissions | changes)


def test_standalone_export_permissions_use_names():
    from prism.release_permissions import make_permissions, release_permissions

    receipt = make_permissions("momentum", "analyzer", None, True)
    assert release_permissions(receipt)[2] == ["Prism_momentum_CE", "Prism_momentum_PE"]
    assert "rms_ids" not in receipt


def test_failed_ownership_does_not_reserve_legs(monkeypatch, tmp_path):
    import sqlite3
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    folder = tmp_path / ".prism"
    folder.mkdir()
    with sqlite3.connect(folder / "plugin-host.sqlite3") as db:
        db.execute("CREATE TABLE checkpoint (name TEXT, day TEXT, pending INTEGER)")
        db.execute("INSERT INTO checkpoint VALUES ('old', '2026-12-24', 1)")
    db.close()
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        with ownership([11, 12], date(2026, 12, 28), "plugin:new"):
            pytest.fail("Pending legacy checkpoint should block startup")
    with sqlite3.connect(folder / "pairs.sqlite3") as db:
        assert not db.execute("SELECT * FROM owners").fetchall()
    db.close()


def test_pending_checkpoint_blocks_only_overlapping_legs(monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr("prism.rms.Path.home", lambda: tmp_path)
    folder = tmp_path / ".prism"
    folder.mkdir()
    with closing(sqlite3.connect(folder / "plugin-host.sqlite3")) as db, db:
        db.execute("CREATE TABLE checkpoint (name, day, pending)")
        db.execute("CREATE TABLE checkpoint_pairs (name, day, ce, pe)")
        db.execute("INSERT INTO checkpoint VALUES ('old', '2026-12-24', 1)")
        db.execute("INSERT INTO checkpoint_pairs VALUES ('old', '2026-12-24', 11, 12)")
    with ownership([13, 14], date(2026, 12, 28), "plugin:other"):
        pass
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        with ownership([12, 15], date(2026, 12, 28), "plugin:overlap"):
            pytest.fail("Overlapping leg should be blocked")


def test_verify_legacy_plugin_release(tmp_path):
    from hashlib import sha256
    import json

    from prism.single_file import verify_single_file

    session = "2026-12-24"
    bundle = json.dumps([{"session": session, "ids": [1, 2]}, {"plugin_host": ""}])
    checksum = sha256(bundle.encode()).hexdigest()
    script = tmp_path / "old.py"
    script.write_text(f"if __name__ == '__main__':\n    launch({bundle!r}, {checksum!r})\n")
    receipt = tmp_path / "release.json"
    record = dict(purpose="analyzer", orders_enabled=True, sandbox_session=session,
                  rms_ids=[1, 2], live_enabled=False, sha256=sha256(script.read_bytes()).hexdigest())
    receipt.write_text(json.dumps(record))
    assert verify_single_file(script, receipt) == record
    receipt.write_text(json.dumps(record | {"sandbox_mode": "recurring", "sandbox_session": None}))
    with pytest.raises(ValueError, match="disagree"):
        verify_single_file(script, receipt)


def test_failed_replay_releases_unused_daily_ownership(monkeypatch, tmp_path):
    monkeypatch.setattr("prism.rms.Path.home", lambda: tmp_path)
    day = date(2026, 12, 28)
    with pytest.raises(RuntimeError, match="checkpoint"):
        with ownership([11, 12], day, "plugin:old"):
            raise RuntimeError("Invalid replay checkpoint")
    with ownership([11, 12], day, "plugin:replacement"):
        pass
