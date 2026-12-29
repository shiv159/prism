"""Standalone Prism release. Pass --replay tape.json to check recorded inputs offline."""


from prism.release_permissions import release_permissions


def launch(bundle, expected_digest):
    import argparse
    import hashlib
    import importlib.metadata
    import json
    from pathlib import Path
    import sys
    from types import ModuleType

    if hashlib.sha256(bundle.encode()).hexdigest() != expected_digest:
        raise ValueError("Changed release payload")
    payload, code = json.loads(bundle)
    permissions = payload.get("permissions")
    mode = names = None
    if permissions is not None:
        purpose, session, binding, mode, *_, permission_version = release_permissions(permissions)
        if (purpose == "analyzer") != ("plugin_host" in code):
            raise ValueError("Plugin permissions disagree with payload")
        if permission_version == 2:
            if "session" in payload or "ids" in payload:
                raise ValueError("Duplicate plugin permissions")
            ids, names = None, binding
        else:
            ids = binding
            if session != payload["session"] or ids != payload["ids"]:
                raise ValueError("Plugin permissions disagree with payload")
    else:
        session, ids = payload["session"], payload["ids"]
        permission_version = 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, required="plugin_host" not in code)
    args = parser.parse_args()
    if list(sys.version_info[:2]) != payload["python"]:
        raise RuntimeError(f"Requires Python {payload['python']}")
    if permission_version == 2 and session and not args.replay:
        from datetime import datetime, timedelta, timezone

        if datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat() != session:
            print("Outside authorized Analyzer session", flush=True)
            return
    actual = {k: importlib.metadata.version(k) for k in payload["versions"]}
    allowed = (payload["versions"], payload["host_versions"])
    if permission_version == 2:
        allowed = (payload["versions"],) if args.replay else (payload["host_versions"],)
    if actual not in allowed:
        raise RuntimeError(f"Untested dependencies {actual}. Check release.json")

    def load(name):
        module = ModuleType(name)
        body = code[name].replace(
            "from prism.plugin_runtime import ", "from _prism_embedded_runtime import "
        )
        body = body.replace(
            "from prism.rms import ", "from _prism_embedded_rms import "
        )
        body = body.replace(
            "from prism.run_monitor import ", "from _prism_embedded_monitor import "
        )
        exec(compile(body, f"<{name}>", "exec"), module.__dict__)
        return module

    sys.modules["_prism_embedded_runtime"] = load("plugin_runtime")
    if args.replay:
        offline = load("plugin_offline")
        with args.replay.open("rb") as tape:
            if hashlib.file_digest(tape, "sha256").hexdigest() != payload["tape_sha256"]:
                raise ValueError("Wrong or changed tape")
            tape.seek(0)
            import io
            decisions = offline.decisions(payload["source"], offline.sessions(io.TextIOWrapper(tape, encoding="utf-8")))
        print(json.dumps(decisions, allow_nan=False))
    else:
        sys.modules["_prism_embedded_monitor"] = load("run_monitor")
        sys.modules["_prism_embedded_rms"] = load("rms")
        load("plugin_host").host(
            payload["source"], payload["rms"], session, ids, sandbox_mode=mode, rms_names=names
        )
