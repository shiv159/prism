"""CLI for Phase 2 OpenAlgo Strategy RMS sandbox qualification (A1-A5)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "src"), str(_REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from prism.credentials import CredentialError, credentials_status, load_openalgo
from prism.live.isolation import audit_openalgo
from prism.live.qualify import run_batch_qualification, run_mock_qualification, run_qualification


def _data_dir() -> Path:
    raw = os.environ.get("PRISM_DATA_DIR")
    if raw:
        return Path(raw)
    if os.name == "nt":
        return Path(r"C:\trading\prism-data")
    return Path.cwd() / "prism-data"


def _run_dir(tag: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return _data_dir() / "openalgo-qualification" / f"{tag}-{stamp}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAlgo Strategy RMS sandbox qualification CLI")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check-config", action="store_true", help="Inspect external openalgo.env and OpenAlgo isolation (offline)")
    group.add_argument("--mock", action="store_true", help="Run all 12 checks against in-process loopback mock server")
    group.add_argument("--read-only", action="store_true", help="Run non-mutating checks against real local OpenAlgo")
    group.add_argument("--run-authorized", action="store_true", help="Run full A1-A5 suite against real local OpenAlgo")
    parser.add_argument(
        "--openalgo-dir",
        default=r"C:\trading\prism-openalgo" if os.name == "nt" else "./openalgo",
        help="Path to local OpenAlgo server checkout",
    )
    parser.add_argument(
        "--authorize-sandbox-orders",
        action="store_true",
        help="Explicitly authorize simulated Strategy RMS actions",
    )
    parser.add_argument(
        "--route",
        choices=("batch", "signal"),
        default="batch",
        help="Option 2A batch mode (default for index options) or legacy signal mode",
    )
    parser.add_argument(
        "--batch-strategy-id",
        type=int,
        default=1,
        help="OpenAlgo batch strategy ID for Option 2A qualification",
    )
    args = parser.parse_args(argv)

    if args.check_config:
        creds_meta = credentials_status()
        iso = audit_openalgo(args.openalgo_dir)
        payload = {
            "external_dir_valid": creds_meta["external_dir_valid"],
            "openalgo_credentials": creds_meta["openalgo"],
            "openalgo_isolation": iso.to_dict(),
            "gate": "HOLD",
        }
        print(json.dumps(payload, indent=2))
        return 0 if (creds_meta["openalgo"]["configured"] and iso.isolated) else 1

    if args.mock:
        out_dir = _run_dir("mock")
        summary = run_mock_qualification(out_dir)
        print(f"MOCK {summary['status']}: {len(summary['checks'])} checks (gate={summary['gate']}) -> {out_dir}")
        return 0 if summary["status"] == "PASS" else 1

    try:
        creds = load_openalgo()
    except CredentialError as exc:
        print(f"Credential check failed: {exc}", file=sys.stderr)
        return 2

    iso = audit_openalgo(args.openalgo_dir)
    if not iso.isolated:
        print(f"Isolation audit FAILED: {'; '.join(iso.failures)}", file=sys.stderr)
        return 2

    out_dir = _run_dir("live-ro" if args.read_only else "live-auth")
    mode = "read-only" if args.read_only else "run-authorized"
    if args.route == "batch":
        summary = run_batch_qualification(
            creds,
            iso,
            out_dir,
            mode=mode,
            authorize_sandbox_orders=args.authorize_sandbox_orders,
            batch_strategy_id=args.batch_strategy_id,
        )
    else:
        summary = run_qualification(
            creds,
            iso,
            out_dir,
            mode=mode,
            authorize_sandbox_orders=args.authorize_sandbox_orders,
        )
    print(f"{mode.upper()} ({args.route}) {summary['status']}: gate={summary['gate']} -> {out_dir}")
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
