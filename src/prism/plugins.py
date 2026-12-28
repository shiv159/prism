"""Drop-in strategy commands. Discovery reads source, never imports user files."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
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
    try:
        result = replay(
            source, prepared, meta["rms"], approximation=args.approximate_quotes
        )
    except Exception as exc:
        raise ValueError(f"Could not replay {args.strategy}: {exc}") from exc
    tape = result.pop("tape")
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
        "tape.json": encode(tape),
        "prepared.json": data,
    }
    record.update(
        live_enabled=False, artifacts={n: digest(b) for n, b in files.items()}
    )
    publish(Path(args.out), files | {"plugin.json": encode(record)})
    return summary


def _interpreters(purpose):
    interpreters = {sys.executable: versions()}
    if purpose == "analyzer":
        configured = os.environ.get("PRISM_HOST_PYTHON")
        host = Path(configured or "C:/trading/prism-paper/.venv/Scripts/python.exe")
        if configured or (os.name == "nt" and host.is_file()):
            try:
                check = subprocess.run(
                    [
                        str(host.resolve()),
                        "-I",
                        "-c",
                        "import importlib.metadata as m,json; print(json.dumps({k:m.version(k) for k in ('numpy','pandas','openalgo')}))",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Host dependency probe timed out") from exc
            if check.returncode:
                raise ValueError(
                    f"Host dependencies unavailable: {check.stderr[-400:]}"
                )
            interpreters[str(host.resolve())] = json.loads(check.stdout)
    return interpreters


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
        if digest((run / name).read_bytes()) != record["artifacts"][name]:
            raise ValueError(f"Changed evidence: {name}")
    ids = args.rms_ids
    session = args.sandbox_session
    if ids or session:
        if (
            args.purpose != "analyzer"
            or not session
            or not ids
            or min(ids) <= 0
            or len(set(ids)) != 2
        ):
            raise ValueError(
                "Sandbox requires --purpose analyzer, --sandbox-session and two distinct positive --rms-ids"
            )
    purpose = args.purpose
    interpreters = _interpreters(purpose)
    payload = dict(
        source=source,
        host_versions=next(reversed(interpreters.values())),
        rms=meta["rms"],
        versions=record["versions"],
        python=record["python"],
        session=session and session.isoformat(),
        ids=ids,
        tape_sha256=record["artifacts"]["tape.json"],
    )
    script = build_script(payload, purpose)
    name = f"{args.strategy}_v{meta['strategy']['version']}.py"
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / name
        staged.write_bytes(script)
        for python in interpreters:
            _verify_release(python, staged, run)
    receipt = dict(
        record,
        purpose=purpose,
        sandbox_session=payload["session"],
        rms_ids=ids,
        orders_enabled=bool(session),
        offline_parity=True,
        host_versions=payload["host_versions"],
        script=name,
        sha256=digest(script),
    )
    publish(Path(args.out), {name: script, "release.json": encode(receipt)})
    return dict(
        script=str(Path(args.out) / name), orders_enabled=bool(session), purpose=purpose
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
