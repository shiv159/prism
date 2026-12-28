"""Standalone Prism release. Pass --replay tape.json to check recorded inputs offline."""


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, required="plugin_host" not in code)
    args = parser.parse_args()
    if list(sys.version_info[:2]) != payload["python"]:
        raise RuntimeError(f"Requires Python {payload['python']}")
    actual = {k: importlib.metadata.version(k) for k in payload["versions"]}
    if actual not in (payload["versions"], payload["host_versions"]):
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
        data = args.replay.read_bytes()
        if hashlib.sha256(data).hexdigest() != payload["tape_sha256"]:
            raise ValueError("Wrong or changed tape")
        decisions = load("plugin_offline").decisions(
            payload["source"], json.loads(data)
        )
        print(json.dumps(decisions, allow_nan=False))
    else:
        sys.modules["_prism_embedded_monitor"] = load("run_monitor")
        sys.modules["_prism_embedded_rms"] = load("rms")
        load("plugin_host").host(
            payload["source"], payload["rms"], payload["session"], payload["ids"]
        )
