"""Offline frozen strategy package exporter and integrity verifier (Task 9).

Copies the tested core and, for Prism ownership, the session adapter for one
strategy into a fresh immutable release directory. Never includes secrets, DuckDB,
market archives, or ledgers, and never contacts any broker or host.
"""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any

import yaml

from prism.core.registry import strategy_fingerprint, load_strategy_registry

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src"

_CORE_FILES = (
    "prism/__init__.py",
    "prism/export.py",
    "prism/core/__init__.py",
    "prism/core/context.py",
    "prism/core/decisions.py",
    "prism/core/ema.py",
    "prism/core/indicators.py",
    "prism/core/orb.py",
    "prism/core/reference.py",
    "prism/core/registry.py",
    "prism/core/strike.py",
)

_PACKAGE_REL_FILES = _CORE_FILES + (
    "prism/core/bars.py",
    "prism/credentials.py",
    "prism/lock.py",
    "prism/live/__init__.py",
    "prism/live/bar_builder.py",
    "prism/live/direct_ledger.py",
    "prism/live/direct_runner.py",
    "prism/live/isolation.py",
    "prism/live/oa.py",
    "prism/live/paper_runner.py",
    "prism/live/session.py",
)

_FORBIDDEN_SUFFIXES = frozenset({".env", ".duckdb", ".sqlite", ".sqlite3", ".db", ".pem", ".key"})
_SECRET_PATTERNS = (
    re.compile(r"DHAN_ACCESS_TOKEN\s*="),
    re.compile(r"OPENALGO_API_KEY\s*="),
    re.compile(r"BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY"),
)

_LAUNCHER_SOURCE = '''"""Thin immutable release launcher. Contains NO strategy logic."""

from __future__ import annotations

from pathlib import Path
import sys


def main() -> int:
    pkg_dir = Path(__file__).resolve().parent
    src_dir = str(pkg_dir / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from prism.live.session import launch_from_package

    launch_from_package(pkg_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


_OPENALGO_LAUNCHER_SOURCE = '''"""Verify an OpenAlgo-owned package offline. Never authorize or start a session."""

import json
from pathlib import Path
import sys


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / "src"))
    from prism.export import verify_package_manifest

    manifest = verify_package_manifest(root)
    if manifest.get("execution_owner") != "openalgo":
        raise ValueError("Expected an OpenAlgo-owned package")
    print(json.dumps({
        "status": "verified_only",
        "execution_owner": "openalgo",
        "strategy_id": manifest["strategy_id"],
        "origin_run_id": manifest["origin_run_id"],
        "config_fingerprint": manifest["config_fingerprint"],
        "offline_only": manifest["offline_only"],
        "live_enabled": False,
        "session_started": False,
    }))
'''


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_no_secrets(path: Path, data: bytes) -> None:
    if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
        raise ValueError(f"Forbidden file type in export package: {path.name}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            raise ValueError(f"Potential embedded secret detected in {path.name}")


def _runtime_versions() -> dict[str, str]:
    versions: dict[str, str] = {"python": sys.version.split()[0]}
    for mod_name in ("openalgo", "pandas", "numpy", "yaml", "httpx"):
        try:
            mod = __import__(mod_name)
            versions[mod_name] = str(getattr(mod, "__version__", "unknown"))
        except Exception:
            versions[mod_name] = "missing"
    return versions


def export_strategy(run_dir: Path, strategy_id: str, out: Path, *, execution_owner: str = "prism") -> Path:
    """Export one selected tested strategy from `run_dir` into fresh release dir `out`.

    Returns the path to the generated release `manifest.json`.
    """
    if execution_owner not in ("prism", "openalgo"):
        raise ValueError(f"Unknown execution owner: {execution_owner!r}")
    external = execution_owner == "openalgo"
    run_path = Path(run_dir)
    out_path = Path(out)
    if out_path.exists():
        raise FileExistsError(f"Export output directory already exists: {out_path}")

    manifest_path = run_path / "manifest.json"
    cmp_path = run_path / "comparison.json"
    if not manifest_path.is_file() or not cmp_path.is_file():
        raise FileNotFoundError(f"Run directory missing manifest.json or comparison.json: {run_path}")

    run_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    comparison = json.loads(cmp_path.read_text(encoding="utf-8"))

    # Require exact single strategy selection present in run comparison.
    strategies_map = comparison.get("strategies") or {}
    if strategy_id not in strategies_map:
        raise ValueError(f"Strategy {strategy_id!r} not found in run comparison ({sorted(strategies_map.keys())})")

    strat_report = strategies_map[strategy_id]
    strat_status = str(strat_report.get("decision_status", "INCOMPLETE"))
    offline_only = bool(run_manifest.get("offline_only", False) or strat_status != "CANDIDATE")

    # Resolve frozen strategy configuration from run manifest's config_path if supplied,
    # otherwise fail closed unless strategy YAML is present in run_dir.
    cfg_path_raw = run_manifest.get("config_path")
    cfg_path = Path(cfg_path_raw) if cfg_path_raw else (run_path / "strategy.yaml")
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Source strategy config not found: {cfg_path}")

    expected_cfg_sha = run_manifest.get("config_sha256")
    if expected_cfg_sha:
        actual_cfg_sha = _sha256_file(cfg_path)
        if actual_cfg_sha != expected_cfg_sha:
            raise ValueError(
                f"Config drift detected for {cfg_path}: expected {expected_cfg_sha}, got {actual_cfg_sha}"
            )

    cfg = load_strategy_registry(cfg_path)
    matches = [s for s in cfg.strategies if s.id == strategy_id]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly 1 matching strategy definition for {strategy_id!r}, got {len(matches)}")
    defn = matches[0]

    # Verify optional recorded strategy version matches comparison.
    rep_ver = str(strat_report.get("strategy_version", defn.version))
    if rep_ver != str(defn.version):
        raise ValueError(f"Strategy version drift: report={rep_ver!r}, config={defn.version!r}")

    # Verify source code SHA-256 hashes if recorded in run manifest.
    expected_source_files: dict[str, str] = run_manifest.get("source_files") or {}
    for rel in _PACKAGE_REL_FILES:
        manifest_rel = f"src/{rel}"
        expected_src_sha = expected_source_files.get(manifest_rel)
        if expected_src_sha:
            actual_src_sha = _sha256_file(_SRC_ROOT / rel)
            if actual_src_sha != expected_src_sha:
                raise ValueError(
                    f"Source drift detected for {manifest_rel}: "
                    f"expected {expected_src_sha}, got {actual_src_sha}"
                )

    # Stage release directory contents with SHA-256 manifest.
    out_path.mkdir(parents=True, exist_ok=False)
    try:
        file_hashes: dict[str, str] = {}
        for rel in (_CORE_FILES if external else _PACKAGE_REL_FILES):
            src_file = _SRC_ROOT / rel
            if not src_file.is_file():
                raise FileNotFoundError(f"Missing required package source file: {src_file}")
            data = src_file.read_bytes()
            _check_no_secrets(src_file, data)
            dest = out_path / "src" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            file_hashes[f"src/{rel}"] = _sha256_bytes(data)

        execution = dict(cfg.execution)
        if "slippage_ticks" in run_manifest:
            execution["slippage_ticks"] = int(run_manifest["slippage_ticks"])
        if run_manifest.get("execution", execution) != execution:
            raise ValueError("Effective execution settings differ from tested run")
        if "strategies" in run_manifest:
            tested = [item for item in run_manifest["strategies"] if item["id"] == strategy_id]
            if len(tested) != 1 or tested[0]["fingerprint"] != strategy_fingerprint(defn, execution):
                raise ValueError("Effective strategy fingerprint drift")
        frozen_yaml = {
            "mode_expected": "sandbox",
            "account": {"capital": float(run_manifest.get("capital", cfg.capital))},
            "execution": execution,
            "routes": {} if external else {
                "analyzer": {
                    "adapter": "direct",
                    "mode_expected": "sandbox",
                    "live_enabled": False,
                }
            },
            "strategies": [
                {
                    "id": defn.id,
                    "version": defn.version,
                    "kind": defn.kind,
                    "live_enabled": False,
                    "underlying": defn.underlying,
                    "exchange": defn.exchange,
                    "interval": defn.interval,
                    "product": defn.product,
                    "parameters": dict(defn.parameters),
                    "side_filter": defn.side_filter,
                    "strike_step": defn.strike_step,
                    "strike_offset": defn.strike_offset,
                    "expiry_policy": defn.expiry_policy,
                    "lots": defn.lots,
                    "lot_size": defn.lot_size,
                    "entry_until": defn.entry_until,
                    "exit_at": defn.exit_at,
                    "square_off_cutoff": defn.square_off_cutoff,
                    "risk": {
                        "max_daily_loss": float(defn.max_daily_loss),
                        "max_trades_per_day": int(defn.max_trades_per_day),
                        "option_sl_pct": float(defn.option_sl_pct),
                        "option_target_pct": float(defn.option_target_pct),
                        "overall_sl_mtm": float(defn.overall_sl_mtm),
                        "fee_reserve": float(defn.fee_reserve),
                        "slippage_reserve": float(defn.slippage_reserve),
                    },
                }
            ],
        }
        yaml_bytes = yaml.safe_dump(frozen_yaml, sort_keys=True).encode("utf-8")
        _check_no_secrets(Path("strategy.yaml"), yaml_bytes)
        (out_path / "strategy.yaml").write_bytes(yaml_bytes)
        file_hashes["strategy.yaml"] = _sha256_bytes(yaml_bytes)

        launcher_bytes = (_OPENALGO_LAUNCHER_SOURCE if external else _LAUNCHER_SOURCE).encode("utf-8")
        (out_path / "launcher.py").write_bytes(launcher_bytes)
        file_hashes["launcher.py"] = _sha256_bytes(launcher_bytes)

        release_manifest: dict[str, Any] = {
            "schema_version": 1,
            "execution_owner": execution_owner,
            "origin_run_id": str(run_manifest.get("run_id", run_path.name)),
            "strategy_id": defn.id,
            "strategy_version": defn.version,
            "strategy_kind": defn.kind,
            "config_fingerprint": strategy_fingerprint(defn, execution),
            "decision_status": strat_status,
            "offline_only": offline_only,
            "mode_expected": "sandbox",
            "live_enabled": False,
            "runtime_versions": _runtime_versions(),
            "files": dict(sorted(file_hashes.items())),
        }
        out_manifest = out_path / "manifest.json"
        out_manifest.write_text(json.dumps(release_manifest, indent=2, sort_keys=True), encoding="utf-8")
        return out_manifest
    except Exception:
        shutil.rmtree(out_path, ignore_errors=True)
        raise


def verify_package_manifest(pkg_dir: Path) -> dict[str, Any]:
    """Verify every file hash, absence of forbidden files/secrets, and sandbox-only guards."""
    root = Path(pkg_dir)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing package manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if manifest.get("mode_expected") != "sandbox" or manifest.get("live_enabled") is not False:
        raise ValueError("Exported package violates sandbox-only / live_enabled=false guard")

    expected_files: dict[str, str] = manifest.get("files") or {}
    if not expected_files:
        raise ValueError("Exported package manifest lists no files")

    for rel, want_sha in expected_files.items():
        fp = root / rel
        if not fp.is_file():
            raise ValueError(f"Missing packaged file: {rel}")
        data = fp.read_bytes()
        _check_no_secrets(fp, data)
        got_sha = _sha256_bytes(data)
        if got_sha != want_sha:
            raise ValueError(f"Hash mismatch for {rel}: expected {want_sha}, got {got_sha}")

    # Reject unexpected forbidden files anywhere in package directory.
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in _FORBIDDEN_SUFFIXES:
            raise ValueError(f"Forbidden file found in package: {path.relative_to(root)}")

    return manifest


__all__ = ["export_strategy", "verify_package_manifest"]
