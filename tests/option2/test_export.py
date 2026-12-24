"""Tests for offline frozen strategy export, drift detection, and clean interpreter parity (Task 9)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import pandas as pd
import pytest

from prism.backtest.portfolio import run_independent_backtests
from prism.backtest.reporting import build_comparison_report, write_run_artifacts
from prism.core.registry import build_strategy_instance, load_strategy_registry
from prism.export import export_strategy, verify_package_manifest

IST = timezone(timedelta(hours=5, minutes=30))
REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / "config" / "strategies.yaml"


def _prepare_run_dir(tmp_path: Path, *, cfg_path: Path = CONFIG_PATH, offline_only: bool = True) -> Path:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(15)]
    spot = pd.DataFrame(
        [
            {
                "ts": base + i * 60,
                "open": closes[i - 1] if i > 0 else closes[0],
                "high": max(closes[i - 1] if i > 0 else closes[0], c) + 2.0,
                "low": min(closes[i - 1] if i > 0 else closes[0], c) - 2.0,
                "close": c,
                "volume": 100.0,
            }
            for i, c in enumerate(closes)
        ]
    )
    opts = pd.DataFrame(
        [
            {
                "ts": int(r["ts"]),
                "underlying": "NIFTY",
                "expiry": "2026-03-10",
                "open": 100.0 + idx * 0.5,
                "high": 102.0 + idx * 0.5,
                "low": 98.0 + idx * 0.5,
                "close": 100.0 + idx * 0.5,
                "volume": 50.0,
                "strike": float(k),
                "opt_type": "CE",
                "fill_source": "REAL",
                "estimated": False,
            }
            for idx, r in spot.iterrows()
            for k in (25000, 25050)
        ]
    )
    cfg = load_strategy_registry(cfg_path)
    strats = [build_strategy_instance(d, "2026-03-10") for d in cfg.strategies]
    summaries = run_independent_backtests(spot, opts, strats, capital=cfg.capital, slippage_ticks=2)
    report = build_comparison_report(summaries, definitions={d.id: d for d in cfg.strategies}, expected_sessions=1, min_trades_for_decision=1)
    run_dir = tmp_path / "run_export"
    cfg_sha = sha256(cfg_path.read_bytes()).hexdigest()
    write_run_artifacts(
        run_dir,
        report,
        manifest={
            "schema_version": 1,
            "run_id": "run_export_test",
            "config_path": str(cfg_path),
            "config_sha256": cfg_sha,
            "offline_only": offline_only,
        },
        summaries=summaries,
    )
    return run_dir


def test_openalgo_export_only_verifies(tmp_path: Path) -> None:
    from prism.app import main
    from prism.live.session import launch_from_package

    run = _prepare_run_dir(tmp_path)
    pkg = tmp_path / "external"
    assert main([
        "export", "--run", str(run), "--strategy", "orb_nifty_1m",
        "--out", str(pkg), "--execution-owner", "openalgo", "--format", "directory",
    ]) == 0
    manifest = verify_package_manifest(pkg)
    assert manifest["execution_owner"] == "openalgo"
    assert not (pkg / "src/prism/live").exists()
    assert not load_strategy_registry(pkg / "strategy.yaml").routes
    command = [sys.executable, "-I", str(pkg / "launcher.py")]
    result = json.loads(subprocess.check_output(command, cwd=tmp_path, text=True))
    assert result["status"] == "verified_only"
    assert result["session_started"] is False
    assert result["offline_only"] is True
    assert result["live_enabled"] is False
    assert result["config_fingerprint"] == manifest["config_fingerprint"]
    with pytest.raises(PermissionError, match="externally managed"):
        launch_from_package(pkg)

    (pkg / "strategy.yaml").write_text("changed", encoding="utf-8")
    proc = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "Hash mismatch" in proc.stderr
    with pytest.raises(ValueError, match="Hash mismatch"):
        launch_from_package(pkg)


def test_export_rejects_drift(tmp_path: Path) -> None:
    cfg_copy = tmp_path / "strategies.yaml"
    cfg_copy.write_bytes(CONFIG_PATH.read_bytes())
    run_dir = _prepare_run_dir(tmp_path, cfg_path=cfg_copy)

    # Wrong strategy ID rejected.
    with pytest.raises(ValueError, match="not found"):
        export_strategy(run_dir, "missing_strategy", tmp_path / "pkg_bad_id")

    # Tampered source config fails SHA-256 drift check.
    cfg_copy.write_text(cfg_copy.read_text(encoding="utf-8") + "\n# mutated\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Config drift"):
        export_strategy(run_dir, "orb_nifty_1m", tmp_path / "pkg_drift")

    # Source drift check fails closed if recorded source_files hash changes.
    cfg_copy.write_bytes(CONFIG_PATH.read_bytes())
    pkg_src_drift = tmp_path / "run_src_drift"
    import shutil
    shutil.copytree(run_dir, pkg_src_drift)
    m_path = pkg_src_drift / "manifest.json"
    m_data = json.loads(m_path.read_text(encoding="utf-8"))
    m_data["source_files"] = {"src/prism/core/orb.py": "0" * 64}
    m_path.write_text(json.dumps(m_data), encoding="utf-8")
    with pytest.raises(ValueError, match="Source drift"):
        export_strategy(pkg_src_drift, "orb_nifty_1m", tmp_path / "pkg_src_fail")

    # Valid export succeeds, then tampering any packaged file or dropping a secret fails verification.
    cfg_copy.write_bytes(CONFIG_PATH.read_bytes())
    pkg_dir = tmp_path / "pkg_ok"
    manifest_path = export_strategy(run_dir, "orb_nifty_1m", pkg_dir)
    assert manifest_path.is_file()
    verified = verify_package_manifest(pkg_dir)
    assert verified["execution_owner"] == "prism"
    assert (pkg_dir / "src/prism/live/session.py").is_file()
    assert verified["offline_only"] is True
    assert verified["live_enabled"] is False
    assert verified["mode_expected"] == "sandbox"

    # Existing destination rejected.
    with pytest.raises(FileExistsError):
        export_strategy(run_dir, "orb_nifty_1m", pkg_dir)

    # Tampered file inside package rejected.
    launcher = pkg_dir / "launcher.py"
    launcher.write_text(launcher.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Hash mismatch"):
        verify_package_manifest(pkg_dir)

    # Secret file inside package rejected.
    pkg2 = tmp_path / "pkg_secret"
    export_strategy(run_dir, "orb_nifty_1m", pkg2)
    (pkg2 / "leak.env").write_text("OPENALGO_API_KEY=bad\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Forbidden file"):
        verify_package_manifest(pkg2)


def test_clean_interpreter_parity(tmp_path: Path) -> None:
    run_dir = _prepare_run_dir(tmp_path)
    pkg_dir = tmp_path / "pkg_parity"
    export_strategy(run_dir, "orb_nifty_1m", pkg_dir)

    # Check isolated import resolves strictly to pkg_dir/src and produces identical signals.
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(15)]
    spot_rows = [
        {
            "ts": base + i * 60,
            "open": closes[i - 1] if i > 0 else closes[0],
            "high": max(closes[i - 1] if i > 0 else closes[0], c) + 2.0,
            "low": min(closes[i - 1] if i > 0 else closes[0], c) - 2.0,
            "close": c,
            "volume": 100.0,
        }
        for i, c in enumerate(closes)
    ]
    probe_script = f"""
import json, pathlib, sys
import pandas as pd
pkg = pathlib.Path(r"{pkg_dir}")
repo_src = pathlib.Path(r"{REPO_ROOT}").resolve() / "src"
sys.path = [str(pkg / "src")] + [p for p in sys.path if not p or not pathlib.Path(p).resolve().is_relative_to(repo_src)]
import prism.core.registry as reg
resolved_path = str(pathlib.Path(reg.__file__).resolve())
assert resolved_path.startswith(str((pkg / "src").resolve())), resolved_path
cfg = reg.load_strategy_registry(pkg / "strategy.yaml")
assert len(cfg.strategies) == 1
spot = pd.DataFrame({spot_rows!r})
sigs = reg.evaluate_definition(cfg.strategies[0], spot)
print(json.dumps({{
    "resolved": resolved_path,
    "fingerprint": reg.strategy_fingerprint(cfg.strategies[0], cfg.execution),
    "signals": [(s.ts, s.side, s.strike, s.stop_spot, s.target_spot) for s in sigs],
}}))
"""
    research_out = json.loads(
        subprocess.check_output([sys.executable, "-c", probe_script], text=True, cwd=str(tmp_path))
    )
    assert len(research_out["signals"]) >= 1

    # Also verify under the OpenAlgo host interpreter if present (no writes to host!).
    host_py = Path(r"C:\trading\prism-openalgo\.venv\Scripts\python.exe")
    if host_py.is_file():
        host_out = json.loads(
            subprocess.check_output([str(host_py), "-c", probe_script], text=True, cwd=str(tmp_path))
        )
        assert host_out["fingerprint"] == research_out["fingerprint"]
        assert host_out["signals"] == research_out["signals"]

    # Also export and verify ema_nifty_1m cleanly.
    ema_pkg = tmp_path / "pkg_ema"
    export_strategy(run_dir, "ema_nifty_1m", ema_pkg)
    ema_manifest = verify_package_manifest(ema_pkg)
    assert ema_manifest["strategy_id"] == "ema_nifty_1m"
    assert ema_manifest["offline_only"] is True

    # Exported offline_only package launcher refuses to start.
    proc = subprocess.run([sys.executable, str(pkg_dir / "launcher.py")], capture_output=True, text=True, cwd=str(tmp_path))
    assert proc.returncode != 0
    assert "offline_only" in (proc.stderr + proc.stdout)
