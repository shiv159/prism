"""Offline distribution of a fixed, reviewed module closure."""

import ast
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile

import yaml

from prism.core.registry import registry_from_mapping, release_contract
from prism.export import (
    _SRC_ROOT,
    _check_no_secrets,
    _sha256_file,
    export_strategy,
    verify_package_manifest,
)

_CORE = (
    "core.decisions",
    "core.strike",
    "core.indicators",
    "core.context",
    "core.ema",
    "core.orb",
    "core.registry",
)
_MODULES = _CORE + (
    "hosted.evidence",
    "parity.replay",
)


def verify_single_file(script: Path, receipt: Path) -> dict:
    record = json.loads(receipt.read_bytes())
    if (
        record.get("offline_only") is not (record.get("purpose") == "offline")
        or record.get("live_enabled") is not False
        or _sha256_file(script) != record.get("sha256")
    ):
        raise ValueError("Invalid offline release or script digest")
    _check_no_secrets(script, script.read_bytes())
    return record


def _module(name: str, hashes: dict, allowed: tuple[str, ...]) -> str:
    path = "prism/" + name.replace(".", "/") + ".py"
    data = (_SRC_ROOT / path).read_bytes()
    if sha256(data).hexdigest() != hashes.get("src/" + path):
        raise ValueError(f"Missing or changed tested source: {path}")
    _check_no_secrets(Path(path), data)
    source = data.decode()
    if name == "core.context":
        source = source.split("def source_revision_and_hashes(", 1)[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "prism."
        ):
            if node.module[6:] not in allowed:
                raise ValueError(f"Unexpected internal import: {node.module}")
    return re.sub(r"(?m)^(\s*from )prism\.", r"\1_frozen.", source)


def build_single_file(
    run_dir: Path,
    strategy_id: str,
    out: Path,
    *,
    purpose: str = "offline",
    sandbox_session: date | None = None,
    rms_ids: list[int] | None = None,
) -> Path:
    if purpose not in ("offline", "analyzer"):
        raise ValueError("Export purpose must be offline or analyzer")
    if out.exists():
        raise FileExistsError(out)
    run = json.loads((run_dir / "manifest.json").read_bytes())
    if (
        run.get("schema_version") != 3
        or run.get("live_enabled") is not False
        or not all(
            run.get(k)
            for k in (
                "execution",
                "exit_mode",
                "config_sha256",
                "database_sha256",
                "source_files",
                "strategies",
            )
        )
        or run.get("comparison_sha256") != _sha256_file(run_dir / "comparison.json")
    ):
        raise ValueError("Missing evidence or comparison drift. Repeat the backtest")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        package = Path(tmp) / "checked"
        export_strategy(run_dir, strategy_id, package)
        manifest = verify_package_manifest(package)
        config = yaml.safe_load((package / "strategy.yaml").read_bytes())
        (rule,) = registry_from_mapping(config).strategies
        contract = release_contract(rule, run["exit_mode"])
        (tested,) = [s for s in run["strategies"] if s["id"] == strategy_id]
        if any(tested.get(k) != v for k, v in contract.items()):
            raise ValueError("Strategy requirements drift")
        if (
            rule.kind not in ("orb", "ema")
            or rule.interval != "1m"
            or rule.underlying != "NIFTY"
        ):
            raise ValueError("Unsupported offline adapter")
        record = {
            k: manifest[k]
            for k in (
                "origin_run_id",
                "strategy_id",
                "strategy_version",
                "config_fingerprint",
                "decision_status",
                "execution_owner",
                "runtime_versions",
            )
        }
        if sandbox_session is not None or rms_ids is not None:
            if (purpose != "analyzer" or type(sandbox_session) is not date
                    or not rms_ids or len(rms_ids) != 2 or len(set(rms_ids)) != 2
                    or any(type(i) is not int or i <= 0 for i in rms_ids)
                    or run["exit_mode"] != "premium" or rule.strike_offset != 0
                    or rule.expiry_policy != "nearest_verified"):
                raise ValueError("Sandbox requires one date, a distinct CE/PE pair and ATM premium exits")
        record.update(
            contract,
            purpose=purpose,
            sandbox_session=sandbox_session.isoformat() if sandbox_session else None,
            rms_ids=rms_ids,
            orders_enabled=sandbox_session is not None,
            offline_only=purpose == "offline",
            live_enabled=False,
            format_version=1,
            comparison_sha256=run["comparison_sha256"],
            database_sha256=run["database_sha256"],
            run_manifest_sha256=_sha256_file(run_dir / "manifest.json"),
        )
        hashes = run["source_files"]
        for path in ("prism/single_file.py", "prism/export.py"):
            if hashes.get("src/" + path) != _sha256_file(_SRC_ROOT / path):
                raise ValueError(f"Missing or changed tested source: {path}")
        allowed = _MODULES
        if purpose == "analyzer":
            allowed = _CORE + ("core.bars", "run_monitor", "rms", "hosted.analyzer")
            record["decision_source"] = "OpenAlgo history api"
        modules = [
            ("_frozen." + name, _module(name, hashes, allowed)) for name in allowed
        ]
        entry = _module("hosted.entry", hashes, allowed)
        payload = json.dumps(
            dict(record, modules=modules, config=config),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        digest = sha256(payload.encode()).hexdigest()
        source = entry + f"\n_PAYLOAD = {payload!r}\n_DIGEST = {digest!r}\n"
        source += '\nif __name__ == "__main__":\n    main(_PAYLOAD, _DIGEST)\n'
        stage = Path(tmp) / "release"
        stage.mkdir()
        name = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{rule.id}_v{rule.version}") + ".py"
        script = stage / name
        compile(source, name, "exec")
        script.write_bytes(source.encode())
        receipt = stage / "release.json"
        record.update(sha256=_sha256_file(script), source_files=hashes)
        receipt.write_text(
            json.dumps(record, indent=2, sort_keys=True), encoding="utf-8"
        )
        verify_single_file(script, receipt)
        stage.rename(out)
    return out / name
