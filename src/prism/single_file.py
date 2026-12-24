"""Offline distribution of a fixed, reviewed module closure."""

import ast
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
_OBSERVE = ("core.bars", "hosted.feed", "hosted.policy")
_RMS = ("hosted.guard", "hosted.rms")


def verify_single_file(script: Path, receipt: Path) -> dict:
    record = json.loads(receipt.read_bytes())
    if (
        record.get("offline_only") is not True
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
    if name == "hosted.runtime" and "hosted.rms" not in allowed:
        source = source.replace(
            "from prism.hosted.rms import reconcile_pair, request_start",
            'raise ValueError("Observation has no RMS adapter")',
        )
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
    qualification: Path | None = None,
) -> Path:
    if purpose not in ("offline", "analyzer", "observe", "sandbox") or (
        purpose in ("offline", "analyzer")
    ) != (qualification is None):
        raise ValueError(
            "Qualification is required only for observe and sandbox builds"
        )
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
        export_strategy(run_dir, strategy_id, package, execution_owner="openalgo")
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
        record.update(
            contract,
            purpose=purpose,
            offline_only=True,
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
            allowed = _CORE + ("core.bars", "hosted.analyzer")
            record["decision_source"] = "OpenAlgo history api"
            record["orders_enabled"] = False
        if qualification is not None:
            from prism.qualification import bind_qualification

            if (
                run.get("evidence_complete") is not True
                or run.get("offline_only") is not True
            ):
                raise ValueError("Qualification needs a complete prepared offline run")
            if run["exit_mode"] != "premium":
                raise ValueError("Hosted qualification requires premium exits")
            if hashes.get("src/prism/qualification.py") != _sha256_file(
                _SRC_ROOT / "prism/qualification.py"
            ):
                raise ValueError("Changed qualification code")
            bind_qualification(record, qualification)
            allowed += _OBSERVE
            if purpose == "sandbox":
                allowed += _RMS
            allowed += ("hosted.runtime",)
            if purpose == "observe":
                allowed += ("hosted.observation",)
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
        if qualification is not None:
            source += '''
def run_fixture(identity, approval, client, clock, recorder, guard=None):
    """Rehearse on an injected offline host. No environment-based activation."""
    if getattr(client, "offline_fixture", None) is not True:
        raise ValueError("Only injected offline fixtures are permitted")
    release, rule = load_release(_PAYLOAD, _DIGEST)
    release["sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    for key in ("host_script_id", "account_alias", "rms_ids", "rms_config_digest"):
        if key in identity:
            release[key] = identity[key]
    return sys.modules["_frozen.hosted.runtime"].run_hosted(
        release, rule, approval, client, clock, recorder, guard)
'''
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
