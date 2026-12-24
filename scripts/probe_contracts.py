import argparse
import os
import json
from pathlib import Path

import yaml
import probe_dhan
import probe_openalgo
import probe_sdk

ROOT = Path(__file__).resolve().parents[1]


def validate_config(config):
    if config["mode_expected"] != "sandbox" or not config["account"]["capital"] > 0:
        raise ValueError("unsafe account")
    if not config["strategies"] or any(
        s.get("mode") not in ("research", "shadow")
        or s.get("live_enabled", s.get("mode") != "shadow") is not False
        for s in config["strategies"]
    ):
        raise ValueError("offline strategies require shadow or live-disabled research mode")


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--offline", action="store_true")
    group.add_argument("--manifest", action="store_true")
    args = parser.parse_args()
    cases = probe_dhan.manifest()
    if args.manifest:
        print(json.dumps([probe_dhan.request(c) for c in cases], indent=2))
        return
    validate_config(yaml.safe_load((ROOT / "config/strategies.yaml").read_text()))
    result = dict(**probe_openalgo.evidence(),
                  portfolio=probe_sdk.check_sdk(), reference_sdk_only=probe_sdk.reference_checks(),
                  normalized_mock_cases=probe_dhan.simulate(cases, probe_dhan.fixture),
                  unverified=["Dhan", "reference eras", "RMS sandbox", "Linux ARM64"])
    content = json.dumps(result, indent=2, sort_keys=True)
    directory = Path(os.getenv("PRISM_DATA_DIR") or (
        "C:/trading/prism-data" if os.name == "nt" else Path.home() / ".prism-data"))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "offline.json").write_text(content)
    (directory / "offline.md").write_text("# Mock evidence\n\n```json\n" + content + "\n```\n")
    print(content)


if __name__ == "__main__":
    main()
