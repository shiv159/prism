import json
import runpy
from hashlib import sha256
import subprocess
import sys
import time

import pytest

from prism.core.context import source_revision_and_hashes
from prism.core.registry import (
    load_strategy_registry,
    release_contract,
    strategy_fingerprint,
)
from prism.single_file import build_single_file
from tests.option2.test_export import _prepare_run_dir, CONFIG_PATH


def save(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")
    return sha256(path.read_bytes()).hexdigest()


def fixture(root, purpose):
    run = _prepare_run_dir(root)
    cfg = load_strategy_registry(CONFIG_PATH)
    d = cfg.strategies[0]
    fp = strategy_fingerprint(d, cfg.execution)
    manifest = run / "manifest.json"
    meta = json.loads(manifest.read_bytes())
    comparison = run / "comparison.json"
    report = json.loads(comparison.read_bytes())
    report["strategies"][d.id]["decision_status"] = "CANDIDATE"
    comparison_hash = save(comparison, report)
    meta.update(source_revision_and_hashes())
    meta.update(
        schema_version=3,
        execution=cfg.execution,
        exit_mode="premium",
        evidence_complete=True,
        comparison_sha256=comparison_hash,
        live_enabled=False,
        database_sha256="a" * 64,
        strategies=[dict(id=d.id, fingerprint=fp, **release_contract(d, "premium"))],
    )
    run_hash = save(manifest, meta)
    gates = dict.fromkeys(["historical", "offline_4a", "A", "B", "C", "D"], "PASS")
    evidence = dict(
        gates=gates,
        config_fingerprint=fp,
        run_manifest_sha256=run_hash,
        comparison_sha256=comparison_hash,
        purpose=purpose,
    )
    spot = dict(instrument="NIFTY", exchange="NSE_INDEX", interval_s=60)
    bars = dict(
        valid_pairs=16,
        matched=16,
        missing=0,
        extra=0,
        exact_ohlc=16,
        left=dict(
            rows=16,
            duplicates=0,
            source=dict(spot, source_kind="dhan", sha256="a" * 64),
        ),
        right=dict(
            rows=16,
            duplicates=0,
            source=dict(spot, source_kind="history", sha256="a" * 64),
        ),
    )
    replay = dict(
        config_fingerprint=fp,
        origin_run_id=meta["run_id"],
        denominator=2,
        matches=2,
        verdicts=dict(A="PASS", C="PASS"),
        events_sha256="c" * 64,
    )
    digest = save(
        root / "evidence.json",
        dict(
            evidence, bars=bars, replay=replay, contract_checks=1, contract_mismatches=0
        ),
    )
    now = time.time()
    record = dict(
        evidence,
        evidence_file="evidence.json",
        evidence_sha256=digest,
        issued_ts=now - 10,
        expires_ts=now + 3600,
    )
    path = root / "qualification.json"
    save(path, record)
    return run, d.id, path


@pytest.mark.parametrize("purpose", ["observe", "sandbox"])
def test_release_is_inert_and_digest_bound(tmp_path, purpose, monkeypatch):
    from tests.option2.test_hosted_policy import Fixture, T
    from tests.option2.test_hosted_rms import Fake

    monkeypatch.setattr(time, "time", lambda: T + 900)
    run, strategy, record = fixture(tmp_path, purpose)
    script = build_single_file(
        run, strategy, tmp_path / "release", purpose=purpose, qualification=record
    )
    data = json.loads(
        subprocess.check_output([sys.executable, "-I", str(script)], cwd=tmp_path)
    )
    assert (
        data["offline_only"]
        and data["purpose"] == purpose
        and data["live_enabled"] is False
    )
    client = Fixture()
    identity = dict(account_alias="fixture", host_script_id="77")
    guard = None
    if purpose == "sandbox":

        class Venue(Fake):
            def decision(self, side="CE"):
                result = super().decision(side)
                result["contract"]["strike"] = 22050
                return result

            def snapshot(self, *args):
                self.now = client.now
                return super().snapshot(*args)

        client.rms = Venue(tmp_path / "guard.sqlite")
        client.binding = client.rms.binding
        from prism.hosted.rms import config_digest

        client.binding["config"]["slippage_reserve"] = 0
        client.binding["rms_config_digest"] = config_digest(client.binding["config"])
        for status in client.rms.data["status"].values():
            status["config"]["slippage_reserve"] = 0
        client.contract = lambda signal: client.rms.decision(signal["side"])["contract"]
        guard = client.rms.guard()
        for key in ("rms_ids", "rms_config_digest"):
            identity[key] = client.binding[key]
    approval = dict(
        identity,
        sha256=sha256(script.read_bytes()).hexdigest(),
        config_fingerprint=data["config_fingerprint"],
        purpose=purpose,
        permitted_dates=["2026-12-23"],
        expires_ts=T + 2000,
        live_enabled=False,
    )
    rows = []
    rehearsal = runpy.run_path(str(script))["run_fixture"]
    rehearsal(identity, approval, client, client.clock, rows, guard)
    assert client.closed
    assert [r["signal"]["side"] for r in rows if r["type"] == "decision"] == ["CE"]
    if guard:
        assert client.rms.calls == [(1, "sandbox")]
        assert any(row["type"] == "ack" for row in rows)
    else:
        assert "hosted.rms" not in script.read_text()
    (tmp_path / "evidence.json").write_text("{}")
    with pytest.raises(ValueError):
        build_single_file(
            run, strategy, tmp_path / "bad", purpose=purpose, qualification=record
        )


def test_missing_parity_blocks_export(tmp_path):
    run, strategy, record = fixture(tmp_path, "sandbox")
    evidence = tmp_path / "evidence.json"
    data = json.loads(evidence.read_bytes())
    data["bars"]["missing"] = 1
    digest = save(evidence, data)
    save(record, dict(json.loads(record.read_bytes()), evidence_sha256=digest))
    with pytest.raises(ValueError):
        build_single_file(run, strategy, tmp_path / "bad", purpose="sandbox", qualification=record)
    assert not (tmp_path / "bad").exists()


def test_recording_bound_to_installed_export(tmp_path, monkeypatch):
    from prism.hosted.evidence import EvidenceWriter, read_events
    from prism.parity.report import run as compare
    from tests.option2.test_hosted_policy import Fixture, T

    monkeypatch.setattr(time, "time", lambda: T + 900)
    run, strategy, record = fixture(tmp_path, "observe")
    script = build_single_file(
        run, strategy, tmp_path / "release", purpose="observe", qualification=record
    )
    receipt = script.parent / "release.json"
    data = json.loads(receipt.read_bytes())
    installed = script.rename(tmp_path / "renamed_123.py")
    identity = dict(account_alias="fixture", host_script_id=installed.stem)
    approval = dict(
        identity,
        sha256=data["sha256"],
        config_fingerprint=data["config_fingerprint"],
        purpose="observe",
        permitted_dates=["2026-12-23"],
        expires_ts=T + 2000,
        live_enabled=False,
        max_decisions=1,
    )
    feed = Fixture()
    tape = tmp_path / "recorded"
    with EvidenceWriter(tape) as writer:
        runpy.run_path(str(installed))["run_fixture"](
            identity, approval, feed, feed.clock, writer
        )
    assert feed.closed and read_events(tape)[-1]["type"] == "decision"
    options = dict(receipt=receipt, installed=installed)
    out = tmp_path / "ok"
    assert compare(run, strategy, tape, out, **options) == 0
    assert json.loads((out / "report.json").read_bytes())["installed_verified"]
    for field in (
        "origin_run_id",
        "config_fingerprint",
        "strategy_id",
        "release_digest",
        "host_script_id",
        "decision_id",
    ):
        bad = tmp_path / field
        with EvidenceWriter(bad) as writer:
            for row in read_events(tape):
                if field in row:
                    row[field] = "wrong"
                writer.append(row)
        assert compare(run, strategy, bad, tmp_path / (field + "-out"), **options) == 1
    installed.write_bytes(installed.read_bytes() + b"\n")
    assert compare(run, strategy, tape, tmp_path / "edited", **options) == 1
