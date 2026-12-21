"""CLI for the gated 7-slot March 2026 Dhan preflight (dry-run by default)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "src"), str(_REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx

from prism.credentials import CredentialError, DhanCreds, load_dhan
from prism.data.preflight import (
    MAX_PREFLIGHT_REQUESTS,
    _expected_day_minutes,
    build_preflight_plan,
    run_preflight,
    write_expiry_registry_template,
)


def _data_dir() -> Path:
    raw = os.environ.get("PRISM_DATA_DIR")
    if raw:
        return Path(raw)
    return Path(r"C:\trading\prism-data") if os.name == "nt" else Path.cwd() / "prism-data"


def _mock_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content.decode("utf-8"))
    ts = _expected_day_minutes(body["fromDate"])
    n = len(ts)
    if str(request.url).endswith("/rollingoption"):
        return httpx.Response(
            200,
            json={
                "data": {
                    "ce": {
                        "open": [110.0] * n,
                        "high": [112.0] * n,
                        "low": [108.0] * n,
                        "close": [111.0] * n,
                        "volume": [100.0] * n,
                        "timestamp": ts,
                        "strike": [25000.0] * n,
                        "spot": [25005.0] * n,
                        "iv": [14.0] * n,
                        "oi": [1000.0] * n,
                    },
                    "pe": None,
                }
            },
        )
    return httpx.Response(
        200,
        json={
            "open": [25000.0] * n,
            "high": [25010.0] * n,
            "low": [24990.0] * n,
            "close": [25005.0] * n,
            "volume": [500.0] * n,
            "timestamp": ts,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="March 2026 7-slot Dhan preflight CLI")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="Write preflight plan JSON offline (default)")
    group.add_argument("--mock", action="store_true", help="Exercise 7-slot ledger on httpx.MockTransport")
    group.add_argument("--template", action="store_true", help="Write UNVERIFIED March expiry registry CSV template")
    group.add_argument("--run-authorized", action="store_true", help="Run authorized read-only preflight (no override)")
    parser.add_argument("--dated-evidence", default=None, help="Path to verified NSE expiry evidence CSV")
    parser.add_argument("--clock-security-id", default=None, help="Resolved historical NFO clock securityId")
    parser.add_argument("--confirm-preflight-budget", type=int, default=0)
    parser.add_argument("--cache-db", default=None, help="Optional read-only DuckDB cache path for March 9 comparison")
    parser.add_argument("--out-dir", default=None)
    args = parser.parse_args(argv)

    plan = build_preflight_plan(
        dated_evidence=args.dated_evidence,
        clock_security_id=args.clock_security_id,
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out_dir) if args.out_dir else _data_dir() / "dhan-preflight" / stamp

    if args.template:
        out_csv = out_dir / "march-2026-expiry-template.csv"
        candidate_days = [date(2026, 3, d) for d in (2, 9, 10, 17, 24, 30)]
        write_expiry_registry_template(out_csv, candidate_days)
        print(f"TEMPLATE OK: {out_csv}")
        return 0

    if args.mock:
        after_hours = datetime(2026, 3, 9, 17, 0, tzinfo=timezone.utc)
        summary = run_preflight(
            DhanCreds(client_id="MOCK_C", access_token="MOCK_T"),
            plan,
            out_dir,
            transport=httpx.MockTransport(_mock_handler),
            now_ist=after_hours,
            cache_db=Path(args.cache_db) if args.cache_db else None,
            allow_live=False,
        )
        print(f"PREFLIGHT MOCK {summary['status']}: attempted={summary['attempted']} blocked={summary['skipped_blocked']} omitted={summary['skipped_omitted']} -> {out_dir}")
        return 0 if summary["status"] == "PASS" else 1

    if args.run_authorized:
        if not (1 <= args.confirm_preflight_budget <= MAX_PREFLIGHT_REQUESTS):
            print(f"Refused: --confirm-preflight-budget must be 1..{MAX_PREFLIGHT_REQUESTS}", file=sys.stderr)
            return 2
        try:
            creds = load_dhan()
        except CredentialError as exc:
            print(f"Credential check failed: {exc}", file=sys.stderr)
            return 2
        summary = run_preflight(
            creds,
            plan,
            out_dir,
            max_requests=args.confirm_preflight_budget,
            cache_db=Path(args.cache_db) if args.cache_db else None,
            allow_live=True,
        )
        print(f"PREFLIGHT LIVE {summary['status']}: attempted={summary['attempted']} -> {out_dir}")
        return 0 if summary["status"] == "PASS" else 1

    # Default: --dry-run
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_file = out_dir / "preflight-plan.json"
    plan_file.write_text(json.dumps({"slots": plan, "http_calls_sent": 0}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"PREFLIGHT DRY-RUN OK: {len(plan)} slots ({sum(s['status']=='READY' for s in plan)} ready, {sum(s['status']=='BLOCKED' for s in plan)} blocked, {sum(s['status']=='OMITTED' for s in plan)} omitted) -> {plan_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
