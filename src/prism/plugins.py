"""Drop-in strategy commands. Discovery reads source, never imports user files."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from prism.export import _check_no_secrets
from prism.plugin_runtime import inspect_plugin

from prism.rms import DEFAULTS as DEFAULTS, settings

ROOT = Path(__file__).parent


def discover(folder):
    found, errors, seen = {}, {}, set()
    for path in sorted(folder.glob("*.py")):
        try:
            source = path.read_text(encoding="utf-8-sig")
            _check_no_secrets(path, source.encode())
            meta = inspect_plugin(source)
            strategy = meta["strategy"]
            if (
                strategy.get("underlying", "NIFTY") != "NIFTY"
                or strategy.get("timeframe", "1m") != "1m"
            ):
                raise ValueError("Use NIFTY 1m as base and resample completed bars")
            meta["rms"] = settings(meta["rms"])
            name = strategy["id"]
            if name in seen:
                found.pop(name, None)
                raise ValueError(f"Duplicate strategy ID {name}")
            seen.add(name)
            found[name] = (path, source, meta)
        except (ValueError, OSError, SyntaxError, TypeError) as exc:
            errors[str(path)] = str(exc)
    return found, errors


def digest(data):
    return hashlib.sha256(data).hexdigest()


def artifact_digest(value):
    if isinstance(value, Path):
        with value.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return digest(value)


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, indent=2).encode()


def versions():
    return {
        name: importlib.metadata.version(name)
        for name in ("pandas", "numpy", "openalgo")
    }


def fingerprint(source, meta):
    from prism.core.context import source_revision_and_hashes

    return dict(
        source_sha256=digest(source.encode()),
        metadata=meta,
        versions=versions(),
        python=list(sys.version_info[:2]),
        files=source_revision_and_hashes()["source_files"],
    )


def publish(folder, files):
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        raise FileExistsError(folder)
    with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
        stage = Path(temp) / "result"
        stage.mkdir()
        for name, data in files.items():
            if isinstance(data, Path):
                data.replace(stage / name)
            else:
                (stage / name).write_bytes(data)
        stage.rename(folder)


def backtest(args, source, meta):
    from prism.plugin_replay import replay

    if (
        not args.prepared
        or not args.out
        or args.exit_mode != "premium"
        or any(
            v is not None
            for v in (
                args.strategies,
                args.db,
                args.start,
                args.end,
                args.expiry_registry,
                args.capital,
                args.slippage_ticks,
                args.spot_csv,
                args.options_csv,
                args.expiry,
                args.expected_sessions,
            )
        )
        or args.config != "config/strategies.yaml"
        or args.min_trades != 30
    ):
        raise ValueError(
            "Plugin replay requires --prepared and --out. Use plugin RMS and prepared execution settings."
        )
    if Path(args.out).exists():
        raise FileExistsError(args.out)
    prepared = Path(args.prepared)
    data = prepared.read_bytes()
    plan = json.loads(data)
    if plan.get("status") != "VERIFIED_READY" or not plan.get("evidence_complete"):
        raise ValueError("Use a verified prepared dataset")
    record = fingerprint(source, meta)
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        tape = Path(temp) / "tape.json"
        with tape.open("wb") as stream:
            stream.write(b"[")
            first = True

            def write_session(session):
                nonlocal first
                stream.write(b"\n" if first else b",\n")
                stream.write(b"\n".join(b"  " + line for line in encode(session).split(b"\n")))
                first = False

            try:
                result = replay(source, prepared, meta["rms"], approximation=args.approximate_quotes,
                                tape_sink=write_session)
            except Exception as exc:
                raise ValueError(f"Could not replay {args.strategy}: {exc}") from exc
            stream.write(b"]" if first else b"\n]")
        result.pop("tape")
        return publish_plugin_result(args, result, tape, data, record)


def publish_plugin_result(args, result, tape, data, record):
    summary = dict(
        strategy=args.strategy,
        net_pnl=result["net_pnl"],
        trades=len(result["trades"]),
        sensitivity=result["sensitivity"],
        warnings=result.get("warnings", []),
        approximate_quotes=args.approximate_quotes,
    )
    files = {
        "comparison.json": encode(summary),
        "result.json": encode(result),
        "tape.json": tape,
        "prepared.json": data,
    }
    record.update(
        live_enabled=False, artifacts={n: artifact_digest(b) for n, b in files.items()}
    )
    publish(Path(args.out), files | {"plugin.json": encode(record)})
    return summary


def export(args, source, meta):
    if Path(args.out).exists():
        raise FileExistsError(args.out)
    run = Path(args.run)
    expected = fingerprint(source, meta)
    record = json.loads((run / "plugin.json").read_bytes())
    if (
        any(record.get(k) != v for k, v in expected.items())
        or record.get("live_enabled") is not False
    ):
        raise ValueError("Plugin, settings or runtime changed. Repeat the backtest.")
    for name in ("comparison.json", "result.json", "prepared.json", "tape.json"):
        if artifact_digest(run / name) != record["artifacts"][name]:
            raise ValueError(f"Changed evidence: {name}")
    prepared = json.loads((run / "prepared.json").read_bytes())
    if prepared.get("research_selector") or prepared.get("special_sessions"):
        raise ValueError("Custom selectors and session cutoffs are research only")
    if (prepared.get("execution") or {}).get("research_entry_delay"):
        raise ValueError("Delayed-entry simulations are research only")
    from prism.release_permissions import HOST_VERSIONS, make_permissions

    purpose = args.purpose
    permissions = make_permissions(args.strategy, purpose, args.sandbox_session,
                                   getattr(args, "sandbox_recurring", False))
    mode = permissions["sandbox_mode"]
    payload = dict(
        permissions=permissions,
        source=source,
        host_versions=HOST_VERSIONS if purpose == "analyzer" else record["versions"],
        rms=meta["rms"],
        versions=record["versions"],
        python=record["python"],
        tape_sha256=record["artifacts"]["tape.json"],
    )
    script = build_script(payload, purpose)
    name = f"{args.strategy}_v{meta['strategy']['version']}.py"
    receipt = dict(
        record | permissions,
        offline_parity=True,
        host_versions=payload["host_versions"],
        script=name,
        sha256=digest(script),
    )
    from prism.single_file import verify_single_file

    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / name
        staged.write_bytes(script)
        _verify_release(sys.executable, staged, run)
        receipt_path = staged.with_name("release.json")
        receipt_path.write_bytes(encode(receipt))
        verify_single_file(staged, receipt_path)
    publish(Path(args.out), {name: script, "release.json": encode(receipt)})
    return dict(
        script=str(Path(args.out) / name), orders_enabled=mode != "none", purpose=purpose, sandbox_mode=mode
    )


def _verify_release(python, staged, run):
    try:
        check = subprocess.run(
            [
                python,
                "-I",
                str(staged),
                "--replay",
                str((run / "tape.json").resolve()),
            ],
            cwd=staged.parent,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Standalone replay timed out") from exc
    if check.returncode:
        raise ValueError(f"Standalone replay failed: {check.stderr[-800:]}")
    if (
        json.loads(check.stdout)
        != json.loads((run / "result.json").read_bytes())["decisions"]
    ):
        raise ValueError("Standalone decisions differ from the backtest")


def build_script(payload, purpose):
    modules = ["plugin_runtime", "plugin_offline"]
    if purpose == "analyzer":
        modules.extend(["run_monitor", "rms", "plugin_host"])
    code = {m: (ROOT / f"{m}.py").read_text(encoding="utf-8") for m in modules}
    script = (ROOT / "plugin_launcher.py").read_text(encoding="utf-8")
    script = script.replace(
        "from prism.release_permissions import release_permissions",
        (ROOT / "release_permissions.py").read_text(encoding="utf-8"),
    )
    bundle = json.dumps([payload, code], allow_nan=False)
    script += f"\nif __name__ == '__main__':\n    launch({bundle!r}, {digest(bundle.encode())!r})\n"
    compile(script, "<release>", "exec")
    return script.encode()


def dispatch(args):
    if args.command == "compare":
        print((Path(args.run) / "comparison.json").read_text(encoding="utf-8"))
        return 0
    found, errors = discover(args.plugins)
    for path, error in errors.items():
        print(f"{path}: {error}", file=sys.stderr)
    if args.command == "strategies":
        for name, (path, _, meta) in found.items():
            print(f"{name} v{meta['strategy']['version']}  {path}")
        return 2 if errors else 0
    if args.strategy not in found:
        raise ValueError(f"No valid plugin {args.strategy!r} in {args.plugins}")
    _, source, meta = found[args.strategy]
    if args.command == "validate":
        result = dict(meta, versions=versions())
    elif args.command == "backtest":
        result = backtest(args, source, meta)
    else:
        result = export(args, source, meta)
    print(encode(result).decode())
    return 0
