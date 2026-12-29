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
    from prism.release_permissions import release_permissions

    record = json.loads(receipt.read_bytes())
    if (
        record.get("live_enabled") is not False
        or _sha256_file(script) != record.get("sha256")
    ):
        raise ValueError("Invalid offline release or script digest")
    _check_no_secrets(script, script.read_bytes())
    tree = ast.parse(script.read_bytes())
    payload = next((
        node.value for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_PAYLOAD" for target in node.targets)
    ), None)
    record_for_validation = record
    if payload is not None:
        embedded = json.loads(ast.literal_eval(payload))
    else:
        launch = next((
            node.value for guard in tree.body if isinstance(guard, ast.If)
            for node in guard.body if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "launch" and len(node.value.args) == 2
        ), None)
        if launch is None:
            raise ValueError("Missing embedded release")
        bundle = ast.literal_eval(launch.args[0])
        if sha256(bundle.encode()).hexdigest() != ast.literal_eval(launch.args[1]):
            raise ValueError("Bad embedded release digest")
        plugin, code = json.loads(bundle)
        embedded = plugin.get("permissions")
        if embedded is None:
            purpose = "analyzer" if "plugin_host" in code else "offline"
            embedded = dict(purpose=purpose, offline_only=purpose == "offline", live_enabled=False,
                            orders_enabled=bool(plugin["session"]), sandbox_session=plugin["session"],
                            rms_ids=plugin["ids"])
            if "offline_only" not in record:
                record_for_validation = record | {"offline_only": record["purpose"] == "offline"}
            else:
                record_for_validation = record
        else:
            record_for_validation = record
    if release_permissions(embedded) != release_permissions(record_for_validation):
        raise ValueError("Receipt permissions disagree with embedded release")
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
    sandbox_recurring: bool = False,
) -> Path:
    if purpose not in ("offline", "analyzer"):
        raise ValueError("Export purpose must be offline or analyzer")
    if out.exists():
        raise FileExistsError(out)
    run = json.loads((run_dir / "manifest.json").read_bytes())
    if run.get("special_sessions"):
        raise ValueError("Custom historical session cutoffs are research only")
    if (run.get("execution") or {}).get("research_entry_delay"):
        raise ValueError("Delayed-entry simulations are research only")
    if run.get("evidence_complete") is False or run.get("evidence_verified") is False:
        raise ValueError("Cannot export run with incomplete evidence")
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
        from prism.release_permissions import HOST_VERSIONS, make_permissions

        permissions = make_permissions(strategy_id, purpose, sandbox_session, sandbox_recurring)
        if permissions["orders_enabled"] and (
            run["exit_mode"] != "premium" or rule.strike_offset != 0
            or rule.expiry_policy != "nearest_verified"
        ):
            raise ValueError("Sandbox requires ATM premium exits with nearest verified expiry")
        record.update(
            contract,
            **permissions,
            host_versions=HOST_VERSIONS if purpose == "analyzer" else None,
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
        entry = _module("hosted.entry", hashes, (*allowed, "release_permissions"))
        entry = entry.replace(
            "from _frozen.release_permissions import HOST_VERSIONS, release_permissions",
            _module("release_permissions", hashes, allowed),
        )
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
