"""Standalone OpenAlgo strategy or offline research replay."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType

from prism.release_permissions import HOST_VERSIONS, release_permissions


def load_release(payload: str, digest: str):
    if hashlib.sha256(payload.encode()).hexdigest() != digest:
        raise SystemExit("Corrupt embedded payload")
    release = json.loads(payload)
    from importlib.metadata import version

    if sys.version_info[:2] != (3, 12) or version("openalgo") != "2.4.1":
        raise SystemExit("Export requires Python 3.12 and openalgo 2.4.1")
    from importlib.util import find_spec

    for dependency in ("pandas", "numpy", "yaml", "openalgo"):
        if find_spec(dependency) is None:
            raise SystemExit(f"Missing offline dependency: {dependency}")
    try:
        purpose, session, *_ = release_permissions(release)
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit("Invalid release permissions") from exc
    if purpose == "analyzer" and os.environ.get("STRATEGY_ID") and session:
        from datetime import datetime, timedelta, timezone

        if datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat() != session:
            print("Outside authorized Analyzer session", flush=True)
            raise SystemExit(0)
    if "sandbox_mode" in release:
        actual = {name: version(name) for name in ("pandas", "numpy")}
        tested = {name: release["runtime_versions"][name] for name in actual}
        hosted = HOST_VERSIONS.copy()
        hosted.pop("openalgo")
        if release.get("permissions_version") == 2:
            allowed = (hosted,) if release["purpose"] == "analyzer" and os.environ.get("STRATEGY_ID") else (tested,)
        else:
            allowed = (tested, hosted)
        if actual not in allowed:
            raise SystemExit("Untested pandas or NumPy versions")
    for name in (
        "_frozen",
        "_frozen.core",
        "_frozen.hosted",
        "_frozen.parity",
    ):
        package = ModuleType(name)
        package.__path__ = []
        sys.modules[name] = package
    for name, source in release.pop("modules"):
        module = ModuleType(name)
        module.__package__ = name.rpartition(".")[0]
        sys.modules[name] = module
        exec(compile(source, name, "exec", dont_inherit=True), module.__dict__)
    registry = sys.modules["_frozen.core.registry"]
    config = registry.registry_from_mapping(release.pop("config"))
    (rule,) = config.strategies
    if (
        registry.strategy_fingerprint(rule, config.execution)
        != release["config_fingerprint"]
    ):
        raise SystemExit("Configuration drift")
    return release, rule


def main(payload: str, digest: str):
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=Path)
    args = parser.parse_args()
    release, rule = load_release(payload, digest)
    if release["purpose"] == "analyzer":
        if os.environ.get("STRATEGY_ID"):
            sys.modules["_frozen.hosted.analyzer"].run(
                rule, sandbox_session=release["sandbox_session"], rms_ids=release.get("rms_ids"),
                rms_names=release.get("rms_names"),
                sandbox_recurring=release.get("sandbox_mode") == "recurring"
            )
            return
        if args.events:
            parser.error("Use an offline export for recorded event replay")
    elif args.events:
        release = sys.modules["_frozen.parity.replay"].replay_events(args.events, rule)
    print(json.dumps(release, sort_keys=True, allow_nan=False))
