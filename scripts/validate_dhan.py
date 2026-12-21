"""CLI for Phase 1 read-only Dhan v2 historical validation (capped at 10 requests)."""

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

import httpx

from prism.credentials import CredentialError, DhanCreds, credentials_status, load_dhan
from prism.data import dhan_manifest
from prism.data.downloader import MAX_GATE1_REQUESTS, run_probe, store_raw_duckdb


def _data_dir() -> Path:
    raw = os.environ.get("PRISM_DATA_DIR")
    if raw:
        return Path(raw)
    if os.name == "nt":
        return Path(r"C:\trading\prism-data")
    return Path.cwd() / "prism-data"


def _run_dir(tag: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return _data_dir() / "dhan-validation" / f"{tag}-{stamp}"


def _mock_handler(request: httpx.Request) -> httpx.Response:
    ts = [1773028500, 1773028560]
    if str(request.url).endswith("/rollingoption"):
        body = json.loads(request.content.decode("utf-8"))
        side = "ce" if body.get("drvOptionType") == "CALL" else "pe"
        other = "pe" if side == "ce" else "ce"
        return httpx.Response(
            200,
            json={
                "data": {
                    side: {
                        "open": [120.0, 121.0],
                        "high": [125.0, 124.0],
                        "low": [119.0, 120.0],
                        "close": [122.0, 123.0],
                        "volume": [100, 120],
                        "timestamp": ts,
                        "strike": [24000.0, 24000.0],
                        "spot": [24005.0, 24010.0],
                        "iv": [14.5, 14.4],
                        "oi": [10000, 10200],
                    },
                    other: None,
                }
            },
        )
    return httpx.Response(
        200,
        json={
            "open": [24000.0, 24005.0],
            "high": [24010.0, 24015.0],
            "low": [23995.0, 24000.0],
            "close": [24005.0, 24012.0],
            "volume": [500, 520],
            "timestamp": ts,
            "open_interest": [0, 0],
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Dhan v2 historical validation CLI")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check-config", action="store_true", help="Inspect external dhan.env (redacted)")
    group.add_argument("--dry-run", action="store_true", help="Write planned 10-case manifest report offline")
    group.add_argument("--mock", action="store_true", help="Run 10-case probe against httpx.MockTransport")
    group.add_argument("--run-authorized", action="store_true", help="Run authorized live read-only probe")
    group.add_argument(
        "--verify-only", action="store_true",
        help="Check March 9 NIFTY Spot and ATM call online, writing redacted reports only",
    )
    parser.add_argument(
        "--confirm-read-only-budget",
        type=int,
        default=0,
        help="Required for online probes (1-10, exactly 2 for --verify-only)",
    )
    parser.add_argument(
        "--allow-market-hours",
        action="store_true",
        help="Explicitly allow probe between 08:55 and 16:00 IST Mon-Fri",
    )
    args = parser.parse_args(argv)

    if args.check_config:
        status = credentials_status()
        print(json.dumps({"external_dir_valid": status["external_dir_valid"], "dhan": status["dhan"]}, indent=2))
        return 0 if status["dhan"]["configured"] else 1

    cases = dhan_manifest.manifest()[:MAX_GATE1_REQUESTS]

    if args.dry_run:
        out_dir = _run_dir("dry-run")
        out_dir.mkdir(parents=True, exist_ok=True)
        planned = []
        for idx, case in enumerate(cases, 1):
            endpoint, body = dhan_manifest.request(case)
            planned.append({"attempt": idx, "endpoint": endpoint, "params": body})
        report = {"mode": "dry-run", "planned": len(planned), "requests": planned}
        (out_dir / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        lines = [
            "# Dhan Historical Validation Dry-Run",
            "",
            f"- **Planned requests:** {len(planned)} (zero HTTP calls sent)",
            "",
        ]
        for row in planned:
            lines.append(f"- `{row['attempt']}` `{row['endpoint']}` `{json.dumps(row['params'], sort_keys=True)}`")
        lines.append("")
        (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
        print(f"DRY-RUN OK: {out_dir}")
        return 0

    if args.mock:
        out_dir = _run_dir("mock")
        mock_creds = DhanCreds(client_id="MOCK_CLIENT", access_token="MOCK_TOKEN")
        summary = run_probe(
            mock_creds,
            cases,
            out_dir,
            max_requests=MAX_GATE1_REQUESTS,
            min_spacing_s=0.0,
            transport=httpx.MockTransport(_mock_handler),
            check_market_hours=False,
        )
        print(f"MOCK {summary['status']}: {summary['confirmed']}/{summary['planned']} -> {out_dir}")
        return 0 if summary["status"] == "PASS" else 1

    if args.verify_only and args.confirm_read_only_budget != 2:
        print("Refused: --verify-only requires --confirm-read-only-budget 2.", file=sys.stderr)
        return 2
    if not (1 <= args.confirm_read_only_budget <= MAX_GATE1_REQUESTS):
        print(
            f"Refused: --confirm-read-only-budget must be between 1 and {MAX_GATE1_REQUESTS}.",
            file=sys.stderr,
        )
        return 2
    try:
        creds = load_dhan()
    except CredentialError as exc:
        print(f"Credential check failed: {exc}", file=sys.stderr)
        return 2

    out_dir = _run_dir("verify" if args.verify_only else "live")
    selected = cases[: args.confirm_read_only_budget]
    if args.verify_only:
        spot = dict(route="intraday", underlying="NIFTY", day="2026-03-09", end="2026-03-10")
        selected = [spot, dict(spot, route="rollingoption", expiry="WEEK", code=1, offset=0, side="CE")]
    summary = run_probe(
        creds,
        selected,
        out_dir,
        max_requests=args.confirm_read_only_budget,
        allow_market_hours=args.allow_market_hours,
    )
    if not args.verify_only and summary["results"]:
        store_raw_duckdb(_data_dir() / "market.duckdb", summary["results"])
    label = "VERIFY" if args.verify_only else "LIVE"
    print(f"{label} {summary['status']}: {summary['confirmed']}/{summary['planned']} -> {out_dir}")
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
