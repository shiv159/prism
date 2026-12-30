"""Prism research, backtesting, offline comparison and strategy export."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
import json
from pathlib import Path
import sys


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prism",
        description="Prism NIFTY options research, backtesting, comparison and export.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("strategies", help="Inspect drop-in Python strategies without importing them.")
    listing.add_argument("action", choices=["list"])
    validation = sub.add_parser("validate", help="Validate a trusted strategy plugin.")
    validation.add_argument("--strategy", required=True)

    p_dl = sub.add_parser(
        "download", help="Resume validated 30-day historical data windows into DuckDB."
    )
    p_dl.add_argument("--db", required=True)
    p_dl.add_argument("--start", required=True, help="Inclusive IST start date (YYYY-MM-DD).")
    p_dl.add_argument("--end", required=True, help="Inclusive IST end date (YYYY-MM-DD).")
    p_dl.add_argument("--band", type=int, default=10)
    p_dl.add_argument("--underlying", default="NIFTY")

    p_bt = sub.add_parser("backtest", help="Replay a Python strategy against prepared data.")
    p_bt.add_argument("--strategy", required=True)
    p_bt.add_argument("--approximate-quotes", action="store_true",
                      help="Allow a completed-close proxy for plugin quotes.")
    p_bt.add_argument("--prepared", required=True, help="Manifest from data prepare.")
    p_bt.add_argument("--out", required=True)

    p_data = sub.add_parser("data", help="Read-only historical data preparation utilities.")
    data_sub = p_data.add_subparsers(dest="data_command", required=True)
    p_prep = data_sub.add_parser(
        "prepare",
        help="Verify market data and prepare a Python replay manifest.",
    )
    p_prep.add_argument("--database", required=True)
    p_prep.add_argument("--start", required=True, help="Inclusive IST start date (YYYY-MM-DD).")
    p_prep.add_argument("--end", required=True, help="Inclusive IST end date (YYYY-MM-DD).")
    p_prep.add_argument("--config", default="config/execution.yaml")
    p_prep.add_argument("--expiry-registry", default=None)
    p_prep.add_argument("--contract-terms", default=None)
    p_prep.add_argument("--out", required=True, help="Fresh output directory (must not exist).")

    p_cmp = sub.add_parser("compare", help="Display comparison summary from a completed run directory.")
    p_cmp.add_argument("--run", required=True, help="Completed run directory containing comparison.json.")
    p_cmp.add_argument("--json", action="store_true", help="Emit raw JSON instead of concise table.")

    p_exp = sub.add_parser("export", help="Export one tested strategy for OpenAlgo Analyzer.")
    p_exp.add_argument("--run", required=True, help="Completed run directory.")
    p_exp.add_argument("--strategy", required=True, help="Single strategy ID to export.")
    p_exp.add_argument("--out", required=True, help="Fresh release output directory.")
    p_exp.add_argument(
        "--purpose",
        choices=("analyzer", "offline"),
        default="analyzer",
        help="Analyzer records decisions by default; offline disables broker access.",
    )
    sandbox = p_exp.add_mutually_exclusive_group()
    sandbox.add_argument("--sandbox-recurring", action="store_true",
                         help="Authorize recurring Analyzer sandbox orders")
    sandbox.add_argument("--sandbox-session", type=date.fromisoformat, help="Single IST date for Analyzer orders")
    for command in (listing, validation, p_bt, p_exp):
        command.add_argument("--plugins", type=Path, default=Path("strategies"))
    parity = sub.add_parser("parity").add_subparsers(dest="check", required=True)
    bars = parity.add_parser("bars")
    for field in ("left", "right", "out"):
        bars.add_argument("--" + field, required=True, type=Path)
    return parser


def _cmd_download(args: argparse.Namespace) -> int:
    from prism.credentials import CredentialError, load_dhan
    from prism.data.downloader import download_history

    try:
        start_dt = date.fromisoformat(args.start)
        end_dt = date.fromisoformat(args.end)
    except ValueError as exc:
        print(f"download failed: invalid date: {exc}", file=sys.stderr)
        return 2
    if end_dt < start_dt:
        print("download failed: end date precedes start date.", file=sys.stderr)
        return 2
    if not (0 <= int(args.band) <= 10):
        print("download failed: --band must be between 0 and 10.", file=sys.stderr)
        return 2
    try:
        creds = load_dhan()
    except CredentialError as exc:
        print(f"download failed: {exc}", file=sys.stderr)
        return 2
    summary = download_history(
        creds,
        args.db,
        start_dt,
        end_dt,
        strike_band=int(args.band),
        underlying=args.underlying,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary.get("status") == "COMPLETE" else 1


def _cmd_data_prepare(args: argparse.Namespace) -> int:
    from prism.data.contract_planner import prepare_dataset

    try:
        rc, manifest = prepare_dataset(
            database=args.database,
            start_date=args.start,
            end_date=args.end,
            config_path=args.config,
            out_dir=args.out,
            expiry_registry_path=args.expiry_registry,
            contract_terms_path=args.contract_terms,
        )
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"data prepare failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "export" and (args.sandbox_recurring or args.sandbox_session) and args.purpose != "analyzer":
        print("Sandbox authorization requires --purpose analyzer", file=sys.stderr)
        return 2
    if args.command in {"strategies", "validate", "backtest", "export", "compare"}:
        from prism.plugins import dispatch
        try:
            return dispatch(args)
        except (ValueError, OSError, TypeError, RuntimeError, ImportError, KeyError, SyntaxError) as exc:
            print(f"{args.command} failed: {exc}", file=sys.stderr)
            return 2
    if args.command == "download":
        return _cmd_download(args)
    if args.command == "data" and args.data_command == "prepare":
        return _cmd_data_prepare(args)
    if args.command == "parity":
        try:
            from prism.parity import compare
            return compare.run(args.left, args.right, args.out)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(f"parity failed: {exc}", file=sys.stderr)
            return 2
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
