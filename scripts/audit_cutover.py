"""Read-only migration inventory. No host access, approval, or runtime imports."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
# Keep row numbers aligned with the retirement inventory in the migration plan.
ROWS = {
    "1": r"\b(qualify_openalgo|phase3_fakes|qualify|run_mock_qualification|run_qualification)\b",
    "2": r"\b(batch_runner|signal_runner|send_webhook_signal|BatchRunner|SignalRunner)\b",
    "3": r"--execution-owner|\b(export_strategy|export_package|verify_package_manifest|_PACKAGE_REL_FILES|_LAUNCHER_SOURCE|launcher\.py|launch_from_package)\b",
    "4": r"\b(session|direct_runner|direct_ledger|paper_runner|place_order|modify_order|cancel_order|launch_from_package)\b",
    "5": r"\b(runner|state|rms_client|RMSClient)\b|prism(?:\.app)? run",
    "6": r"\b(bar_builder|feed_transport|oa|BarBuilder|websocket-client|websockets)\b",
    "retain_isolation": r"\b(isolation|audit_isolation|setup_openalgo|start_openalgo)\b",
    "all_live": r"prism\.live|live[/\\]|--execution-owner|qualify_openalgo|phase3_fakes",
}
PATTERNS = {key: re.compile(value, re.I) for key, value in ROWS.items()}
UNVERIFIED = [
    "strategy-specific 4B and A-E evidence",
    "external schedules and former consumers",
    "pair ownership, unresolved intents, orders and exposure",
    "host identity, independent exits and rollback owner",
]


def inventory(root):
    hits = {key: {} for key in ROWS}
    paths = [root / name for name in ("README.md", "start.ps1", "pyproject.toml")]
    for directory in ("src", "tests", "scripts", "deploy", "config", ".github", "docs"):
        paths.extend(sorted((root / directory).rglob("*")))
    for path in paths:
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in {
            ".py", ".ps1", ".toml", ".yaml", ".yml", ".md", ".json", ".sh",
            ".cmd", ".bat", ".txt", ".j2", ".in",
        }:
            continue
        name = path.relative_to(root).as_posix()
        if name == "scripts/audit_cutover.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            for key, pattern in PATTERNS.items():
                if pattern.search(line):
                    hits[key].setdefault(name, []).append(number)
    return hits


def baseline(root):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    diff = git("diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z")
    return {
        "revision": git("rev-parse", "HEAD").decode().strip(),
        "tracked_diff_sha256": sha256(diff).hexdigest() if diff else None,
        "untracked_count": untracked.count(b"\0"),
        "lock_sha256": sha256((root / "uv.lock").read_bytes()).hexdigest(),
    }


def rollback_blockers(state, *, schedules_disabled, ownership_transferred,
                      entries_frozen, rms_monitored, artifact, lockfile, trusted):
    """Evaluate fixture evidence only. Never restore, start, or replay anything."""
    blockers = []
    if state.get("flat") is not True or state.get("alerts") != []:
        blockers.append("unresolved RMS evidence")
    for label, confirmed in (
        ("schedules disabled", schedules_disabled),
        ("ownership transferred", ownership_transferred),
        ("entries frozen", entries_frozen),
        ("RMS exits and alerts monitored", rms_monitored),
    ):
        if confirmed is not True:
            blockers.append(label)
    for name, data in (("artifact", artifact), ("lockfile", lockfile)):
        if sha256(data).hexdigest() != trusted.get(name):
            blockers.append(name)
    return blockers


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail for outstanding gates")
    args = parser.parse_args(argv)
    hits = inventory(ROOT)
    blockers = list(UNVERIFIED)
    blockers.extend(f"review row {row}" for row in "123456" if hits[row])
    print(json.dumps(dict(baseline=baseline(ROOT), references=hits,
                          blockers=blockers, status="BLOCKED"), indent=2))
    return int(args.check and bool(blockers))


if __name__ == "__main__":
    raise SystemExit(main())

