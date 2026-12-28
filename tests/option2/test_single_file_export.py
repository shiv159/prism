import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from prism.core.context import source_revision_and_hashes
from prism.core.registry import (
    load_strategy_registry,
    release_contract,
    strategy_fingerprint,
)
from prism.single_file import build_single_file, verify_single_file
from tests.option2.test_export import _prepare_run_dir, CONFIG_PATH


@pytest.mark.parametrize("index", [0, 1])
def test_offline_release(tmp_path, index):
    run = _prepare_run_dir(tmp_path)
    cfg = load_strategy_registry(CONFIG_PATH)
    d = cfg.strategies[index]
    contract = release_contract(d, "premium")
    assert contract["requirements"]["min_completed_bars"] == 16
    assert contract != release_contract(d, "spot")
    m = run / "manifest.json"
    meta = json.loads(m.read_text())
    meta.update(source_revision_and_hashes())
    meta.update(
        schema_version=3,
        execution=cfg.execution,
        exit_mode="premium",
        live_enabled=False,
        database_sha256="a" * 64,
        strategies=[
            dict(
                id=d.id, fingerprint=strategy_fingerprint(d, cfg.execution), **contract
            )
        ],
    )
    m.write_text(json.dumps(meta))
    script = build_single_file(run, d.id, tmp_path / "a")
    second = build_single_file(run, d.id, tmp_path / "b")
    assert second.read_bytes() == script.read_bytes()
    analyzer_script = build_single_file(
        run, d.id, tmp_path / "analyzer", purpose="analyzer"
    )
    analyzer_source = analyzer_script.read_text()
    analyzer_receipt = json.loads(
        (analyzer_script.parent / "release.json").read_text()
    )
    assert analyzer_receipt["orders_enabled"] is False
    assert "_frozen.live" not in analyzer_source
    assert "MinuteBarBuilder" not in analyzer_source
    assert "normalize_ws_tick" not in analyzer_source
    assert "client.strategystart(" in analyzer_source
    assert "/api/v1/placeorder" not in analyzer_source
    subprocess.check_call([sys.executable, "-I", str(analyzer_script)])
    from datetime import date
    import os

    sandbox = build_single_file(
        run, d.id, tmp_path / "sandbox", purpose="analyzer",
        sandbox_session=date(2000, 1, 3),
    )
    bound = verify_single_file(sandbox, sandbox.parent / "release.json")
    assert bound["orders_enabled"] and not bound["live_enabled"]
    assert bound["decision_status"] == analyzer_receipt["decision_status"]
    assert bound["rms_names"] == [f"Prism_{d.id}_CE", f"Prism_{d.id}_PE"]
    assert b"Outside authorized Analyzer session" in subprocess.check_output(
        [sys.executable, "-I", str(sandbox)], env=dict(os.environ, STRATEGY_ID="test")
    )
    with pytest.raises(ValueError, match="requires --purpose analyzer|requires Analyzer"):
        build_single_file(run, d.id, tmp_path / "bad-pair", purpose="offline",
                          sandbox_session=date(2000, 1, 3))
    recurring = build_single_file(
        run, d.id, tmp_path / "recurring", purpose="analyzer",
        sandbox_recurring=True,
    )
    receipt_path = recurring.with_name("release.json")
    receipt = verify_single_file(recurring, receipt_path)
    assert receipt["sandbox_mode"] == "recurring"
    assert receipt["sandbox_session"] is None
    receipt["rms_names"] = ["Prism_other_CE", "Prism_other_PE"]
    receipt_path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="disagree"):
        verify_single_file(recurring, receipt_path)
    renamed = tmp_path / "renamed upload.py"
    renamed.write_bytes(script.read_bytes())
    guard = """
import sys, runpy
def deny_network(event, _args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise SystemExit("network access attempted")
sys.addaudithook(deny_network)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = json.loads(
        subprocess.check_output(
            [sys.executable, "-I", "-c", guard, str(renamed)], cwd=tmp_path
        )
    )
    assert result["offline_only"] and result["strategy_id"] == d.id
    from tests.option2.test_parity_replay import tape
    from prism.parity.replay import replay_events

    events = tape(tmp_path / "bars.jsonl")
    interpreters = [
        Path(sys.executable),
    ]
    for interpreter in interpreters:
        if interpreter.exists():
            rows = subprocess.check_output(
                [str(interpreter), "-I", str(renamed), "--events", str(events)],
                cwd=tmp_path,
            )
            assert json.loads(rows) == replay_events(events, d)
    receipt = script.parent / "release.json"
    assert (
        verify_single_file(renamed, receipt)["sha256"]
        == sha256(script.read_bytes()).hexdigest()
    )
    renamed.write_bytes(renamed.read_bytes() + b"# edit")
    with pytest.raises(ValueError):
        verify_single_file(renamed, receipt)
    changed = dict(meta, source_files=dict(meta["source_files"]))
    changed["source_files"].pop("src/prism/parity/replay.py")
    m.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="tested source"):
        build_single_file(run, d.id, tmp_path / "bad-source")
    m.write_text(json.dumps(meta))
    (run / "comparison.json").write_text("{}")
    with pytest.raises(ValueError):
        build_single_file(run, d.id, tmp_path / "bad")
