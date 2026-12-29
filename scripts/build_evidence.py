"""Generate verified expiry-registry.csv and contract-terms.csv from local BhavCopy ZIPs.

Offline only (zero network calls). Reads DuckDB in read-only mode and validates
generated CSVs with Prism's strict registry and contract-terms loaders.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from prism.data.bhavcopy import build_evidence_from_bhavcopy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Local market/staging DuckDB path (read-only)")
    parser.add_argument(
        "--bhavcopy-dir",
        type=Path,
        action="append",
        required=True,
        help="Directory containing NSE UDiFF F&O BhavCopy .csv.zip/.csv files (repeatable)",
    )
    parser.add_argument("--start", required=True, help="Inclusive start date (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="Inclusive end date (YYYY-MM-DD)")
    parser.add_argument("--out", type=Path, required=True, help="New output directory")
    parser.add_argument("--underlying", default="NIFTY", help="Index underlying (default: NIFTY)")
    parser.add_argument("--tick-size", type=float, default=None, help="Override tick size (default: reference table)")
    parser.add_argument("--tick-ref", default="NSE/FAOP/67135", help="Tick-size circular reference")
    parser.add_argument(
        "--all-expiry-strikes",
        action="store_true",
        help="Emit contract terms for all BhavCopy strikes of each verified expiry (not just observed rows)",
    )
    args = parser.parse_args(argv)

    summary = build_evidence_from_bhavcopy(
        args.db,
        args.bhavcopy_dir,
        args.out,
        start=args.start,
        end=args.end,
        underlying=args.underlying,
        tick_size=args.tick_size,
        tick_ref=args.tick_ref,
        all_expiry_strikes=args.all_expiry_strikes,
    )
    print(json.dumps(summary, indent=2))
    counts = summary["counts"]
    return 0 if counts["AMBIGUOUS"] == 0 and counts["UNVERIFIED"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
