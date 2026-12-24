"""Offline transition invariants. All RMS evidence comes from a local fake."""

from hashlib import sha256
import json

import pytest

import audit_cutover as audit
from prism.export import export_strategy
from prism.live import session
from test_export import _prepare_run_dir
from test_hosted_rms import Fake


def test_export_never_starts_session(tmp_path, monkeypatch):
    run = _prepare_run_dir(tmp_path)
    monkeypatch.setattr(session, "launch_from_package", lambda *a, **kw: pytest.fail("launch"))
    for owner in ("prism", "openalgo"):
        export_strategy(run, "orb_nifty_1m", tmp_path / owner, execution_owner=owner)
    assert not (tmp_path / "openalgo/src/prism/live").exists()


def test_foreign_package_rejected(tmp_path):
    pkg = tmp_path / "external"
    export_strategy(_prepare_run_dir(tmp_path), "orb_nifty_1m", pkg, execution_owner="openalgo")
    with pytest.raises(PermissionError, match="externally managed"):
        session.launch_from_package(pkg, auth_path=tmp_path / "missing")


def rehearsal(fake, **changes):
    previous = {"artifact": b"previous", "lockfile": b"pinned"}
    trusted = {k: sha256(v).hexdigest() for k, v in previous.items()}
    checks = dict(previous, trusted=trusted, schedules_disabled=True,
                  ownership_transferred=True, entries_frozen=True, rms_monitored=True)
    return audit.rollback_blockers(fake.state(), **(checks | changes))


def test_rollback_rehearsal(tmp_path):
    fake = Fake(tmp_path / "guard")
    fake.start()
    assert rehearsal(fake)
    fake.close()
    assert rehearsal(fake, schedules_disabled=False)
    assert rehearsal(fake, ownership_transferred=False)
    assert rehearsal(fake, entries_frozen=False)
    assert rehearsal(fake, rms_monitored=False)
    assert rehearsal(fake, artifact=b"modified")
    assert rehearsal(fake, lockfile=b"modified")
    assert not rehearsal(fake)
    assert fake.calls == [(1, "sandbox")] and not fake.direct


@pytest.mark.parametrize("problem", ["timeout", "contract", "replacement", "pending"])
def test_rollback_blocked(tmp_path, problem):
    fake = Fake(tmp_path / "guard")
    fake.timeout = problem == "timeout"
    fake.drift = 50 if problem == "contract" else 0
    fake.start()
    if not fake.timeout:
        fake.close()
        run = fake.data["runs"][0]
        if problem == "replacement":
            run["rms_run_id"] += 1
        if problem == "pending":
            fake.data["orders"].append(dict(
                rms_strategy_id=1, rms_run_id=1, order_id="pending",
                contract=run["contract"], quantity=65, filled_quantity=0, status="pending",
            ))
    assert rehearsal(fake)
    assert fake.calls == [(1, "sandbox")] and not fake.direct


def test_retirement_inventory(tmp_path):
    examples = {
        ".github/workflows/check.yml": "python scripts/qualify_openalgo.py",
        "tests/example.py": "from prism.live import batch_runner",
        "deploy/template.j2": r"python path\launcher.py",
        "src/example.py": "'prism/live/direct_runner.py'",
        "README.md": "python -m prism.app run",
        "config/example.yaml": "module: prism.live.feed_transport",
        "scripts/example.ps1": "python -m prism.live.isolation",
    }
    for name, content in examples.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n" + content)
    hits = audit.inventory(tmp_path)
    for row, name in zip([*"123456", "retain_isolation"], examples, strict=True):
        assert hits[row][name] == [2]


def test_no_local_inventory_can_authorize_cutover(monkeypatch, capsys):
    monkeypatch.setattr(audit, "baseline", lambda root: {})
    monkeypatch.setattr(audit, "inventory", lambda root: dict.fromkeys(audit.ROWS, {}))
    assert audit.main(["--check"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "BLOCKED" and result["blockers"]

