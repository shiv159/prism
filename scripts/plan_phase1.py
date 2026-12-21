"""Read-only Phase 1 offline planner CLI for March 2026 NIFTY research.

No credentials, no network calls, no DuckDB writes, and no option prices exported.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "src"), str(_REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import duckdb
from openalgo.backtest import calendar
import pandas as pd

from prism.core.registry import load_strategy_registry
from prism.data.contract_planner import (
    _valid_raw_mask,
    build_coverage_report,
    build_signal_manifest,
    compare_download_estimates,
    generate_candidate_signals,
    load_expiry_registry,
    reconstruct_verified_contracts,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _session_dates(start: date, end: date) -> list[date]:
    cal = calendar.default_calendar()
    days: list[date] = []
    cur = start
    while cur <= end:
        nfo = cal.session("NFO", cur)
        if nfo != cal.session("NSE", cur):
            raise ValueError(f"Differing NSE/NFO session grids on {cur}")
        if nfo:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _load_duckdb_readonly(
    db_path: Path, start: date, end: date
) -> tuple[pd.DataFrame, pd.DataFrame]:
    ts_start = int(datetime(start.year, start.month, start.day, tzinfo=IST).timestamp())
    end_plus = end + timedelta(days=1)
    ts_end = int(datetime(end_plus.year, end_plus.month, end_plus.day, tzinfo=IST).timestamp())
    with duckdb.connect(str(db_path.resolve(strict=True)), read_only=True) as con:
        spot = con.execute(
            """
            SELECT ts, open, high, low, close, volume
            FROM index_1m
            WHERE underlying = 'NIFTY' AND ts >= ? AND ts < ?
            ORDER BY ts
            """,
            [ts_start, ts_end],
        ).df()
        rolling = con.execute(
            """
            SELECT underlying, expiry_flag, expiry_code, rel_strike, opt_type, ts,
                   open, high, low, close, volume, strike, spot, iv, oi
            FROM opt_rolling_1m
            WHERE underlying = 'NIFTY' AND ts >= ? AND ts < ?
            ORDER BY ts, expiry_flag, expiry_code, rel_strike, opt_type
            """,
            [ts_start, ts_end],
        ).df()
    return spot, rolling


def _build_cache_status(
    rolling: pd.DataFrame, session_dates: list[date]
) -> dict[tuple[str, str, str, int, int, str], str]:
    expected_by_day: dict[str, set[int]] = {}
    cal = calendar.default_calendar()
    for day in session_dates:
        nfo = cal.session("NFO", day)
        if nfo:
            expected_by_day[day.isoformat()] = set(range(nfo[0] // 10**9, nfo[1] // 10**9, 60))
    status: dict[tuple[str, str, str, int, int, str], str] = {}
    if rolling.empty:
        return status
    work = rolling.copy()
    work["session_ist"] = [
        datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(IST).date().isoformat()
        for t in work["ts"]
    ]
    for key, grp in work.groupby(
        ["session_ist", "underlying", "expiry_flag", "expiry_code", "rel_strike", "opt_type"],
        sort=False,
    ):
        sess, und, flag, code, offset, side = key
        expected = expected_by_day.get(sess, set())
        ts_vals = grp["ts"].astype(int)
        dup_count = int(ts_vals.duplicated().sum())
        valid = _valid_raw_mask(grp)
        usable_ts = set(grp.loc[valid, "ts"].astype(int).tolist()) & expected
        norm_key = (sess, str(und).upper(), str(flag).upper(), int(code), int(offset), str(side).upper())
        if dup_count > 0 or int((~valid).sum()) > 0:
            status[norm_key] = "review"
        elif expected and usable_ts == expected:
            status[norm_key] = "cached"
        elif usable_ts:
            status[norm_key] = "partial"
        else:
            status[norm_key] = "missing"
    return status


def _render_markdown(
    *,
    start: date,
    end: date,
    session_count: int,
    spot_days: int,
    overlap_days: int,
    summary: dict[str, Any],
    estimates: pd.DataFrame,
    manifest: pd.DataFrame,
    reconstruction_status: dict[str, Any],
) -> str:
    lines = [
        f"# Phase 1 Offline Planning Report · {start.isoformat()} to {end.isoformat()}",
        "",
        "Gate 1 remains on **HOLD**. Read-only local DuckDB analysis only — no Dhan requests, "
        "no credentials, no option prices exported.",
        "",
        "## Scope",
        "",
        f"- Candidate trading sessions (SDK calendar, unverified): **{session_count}**",
        f"- Cached Spot sessions evaluated: **{spot_days}**",
        f"- Sessions with overlapping Spot + rolling option rows: **{overlap_days}**",
        "- Entry must precede each strategy's configured `entry_until` in IST.",
        "- Scheduled exit: **evaluated on candle close (`15:04` close → `15:05` fill, matching OpenAlgo)**",
        f"- Independent NFO clock status: **UNRESOLVED_SOURCE** (`0/{session_count}` sessions)",
        f"- Contract reconstruction: **{reconstruction_status['status']}**",
        "",
        "## Candidate-signal coverage",
        "",
        "| Metric | Result |",
        "|---|---:|",
        f"| Total candidate signals | {summary['total_candidates']} |",
        f"| Matching strike at entry | {summary['entry_available']} |",
        f"| Matching strike at entry + exit signal | {summary['entry_and_exit_signal_available']} |",
        f"| Matching strike at entry + exit fill | {summary['entry_and_exit_fill_available']} |",
        f"| Continuous fixed-strike coverage | {summary['continuous_available']} |",
        f"| Verified & ready for backtest | {summary['ready_for_backtest']} |",
        f"| Missing entry bars | {summary['total_missing_entry']} |",
        f"| Missing intermediate bars | {summary['total_missing_intermediate']} |",
        f"| Missing exit-fill bars | {summary['total_missing_exit_fill']} |",
        f"| Missing Spot bars in holding windows | {summary['total_spot_missing_bars']} |",
        "",
        "### By strategy",
        "",
        "| Strategy | Candidates | Entry | Entry + exit fill | Continuous | Ready |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, stats in summary["by_strategy"].items():
        lines.append(
            f"| {name} | {stats['candidates']} | {stats['entry_available']} | "
            f"{stats['entry_and_exit_fill_available']} | {stats['continuous_available']} | "
            f"{stats['ready_for_backtest']} |"
        )
    lines.extend(
        [
            "",
            "### Estimated strike-band coverage (from Spot close, not observed Dhan ATM)",
            "",
            "| Band | Candidates covered | Coverage |",
            "|---|---:|---:|",
        ]
    )
    for item in summary["strike_band_coverage"]:
        if item["offset"] in (0, 1, 2, 3, 4, 5, 10):
            lines.append(f"| {item['band']} | {item['candidates_covered']}/{summary['total_candidates']} | {item['pct']:.1f}% |")

    core_slots = int((manifest["slot_role"] == "core").sum()) if not manifest.empty else 0
    pad_slots = int((manifest["slot_role"] == "padding").sum()) if not manifest.empty else 0
    lines.extend(
        [
            "",
            f"## Signal-driven manifest (`±1` padding)",
            "",
            f"- Core slots (measured Spot sessions): **{core_slots}**",
            f"- Padding slots (`±1` around core): **{pad_slots}**",
            f"- Total padded slots (measured Spot sessions): **{len(manifest)}**",
            "",
            "## Download estimate comparison (1-day-per-request, conservative)",
            "",
            "| Mode | Basis | Series/day | Gross slots | Cached | Missing opt reqs | Missing spot reqs | Max opt rows | % vs ±10 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for _, row in estimates.iterrows():
        lines.append(
            f"| `{row['mode']}` | {row['estimate_basis']} | {row['series_per_day']:.2f} | "
            f"{int(row['total_series_days_gross'])} | {int(row['cached_series_days'])} | "
            f"{int(row['missing_requests_1day'])} | {int(row['spot_missing_requests_1day'])} | "
            f"{int(row['max_option_rows']):,} | {row['pct_vs_atm10']:.1f}% |"
        )
    lines.extend(
        [
            "",
            "> Two-stage Spot-first budget: fetch missing Spot sessions first "
            f"({int(estimates.iloc[0]['spot_missing_requests_1day'])} requests if 1 day/call), "
            "regenerate exact signals across all sessions, then verify expiries and NFO clock "
            "before authorizing Stage 2 rolling-option downloads.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--start", default="2026-03-01")
    parser.add_argument("--end", default="2026-03-31")
    parser.add_argument("--config", type=Path, default=_REPO_ROOT / "config" / "strategies.yaml")
    parser.add_argument("--expiry-registry", type=Path, default=None)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    days = _session_dates(start, end)
    registry = load_expiry_registry(args.expiry_registry) if args.expiry_registry else None

    spot, rolling = _load_duckdb_readonly(args.database, start, end)
    spot_days = sorted(
        {
            datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(IST).date().isoformat()
            for t in spot["ts"]
        }
    )
    opt_days = sorted(
        {
            datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(IST).date().isoformat()
            for t in rolling["ts"]
        }
    )
    overlap_days = sorted(set(spot_days) & set(opt_days))

    definitions = load_strategy_registry(args.config).strategies
    candidates = pd.concat([
        generate_candidate_signals(
            spot,
            strategies=[(d.id, d.kind, dict(d.parameters, side_filter=d.side_filter,
                                            strike_offset=d.strike_offset))],
            step=d.strike_step,
            entry_until=d.entry_until,
            exit_at=d.exit_at,
            square_off_cutoff=d.square_off_cutoff,
            expiry_registry=registry,
        )
        for d in definitions
    ], ignore_index=True)
    cache_status = _build_cache_status(rolling, days)
    manifest = build_signal_manifest(candidates, cache_status=cache_status, offset_pad=1, max_offset=10)
    coverage, summary = build_coverage_report(candidates, rolling, spot, expiry_registry=registry)

    # Cached option slot counts by mode/band for exact reuse accounting.
    week1_cached = {
        k for k, v in cache_status.items() if k[2] == "WEEK" and k[3] == 1 and v == "cached"
    }
    core_keys = {
        (
            str(r["session_ist"]),
            str(r["underlying"]),
            str(r["expiry_flag"]),
            int(r["expiry_code"]),
            int(r["offset"]),
            str(r["side"]),
        )
        for _, r in manifest.loc[manifest["slot_role"] == "core"].iterrows()
    }
    padded_keys = {
        (
            str(r["session_ist"]),
            str(r["underlying"]),
            str(r["expiry_flag"]),
            int(r["expiry_code"]),
            int(r["offset"]),
            str(r["side"]),
        )
        for _, r in manifest.iterrows()
    }
    cached_by_band = {
        "signal_driven_exact": len(week1_cached & core_keys),
        "signal_driven_padded": len(week1_cached & padded_keys),
        "fixed_atm_4": sum(1 for k in week1_cached if abs(k[4]) <= 4),
        "fixed_atm_5": sum(1 for k in week1_cached if abs(k[4]) <= 5),
        "fixed_atm_10": sum(1 for k in week1_cached if abs(k[4]) <= 10),
    }
    estimates = compare_download_estimates(
        manifest,
        session_count=len(days),
        spot_cached_sessions=len(spot_days),
        spot_measured_sessions=len(spot_days),
        cached_option_slots_by_band=cached_by_band,
        clock_missing_sessions=len(days),
        offset_pad=1,
    )

    if registry is None:
        recon_status: dict[str, Any] = {"status": "SKIPPED_NO_EXPIRY_REGISTRY"}
    else:
        try:
            recon = reconstruct_verified_contracts(rolling, spot, registry)
            recon_status = {"status": "OK", "audit": recon.audit}
        except Exception as exc:  # surface exact refusal honestly
            recon_status = {"status": f"BLOCKED: {type(exc).__name__}: {exc}"}

    if args.output.exists() and not args.overwrite:
        raise FileExistsError(f"Output directory exists (pass --overwrite): {args.output}")
    args.output.mkdir(parents=True, exist_ok=True)

    # Never export prices in planning CSVs.
    cand_export = candidates.drop(columns=["decision_close", "stop_spot", "target_spot"])
    cand_export.to_csv(args.output / "candidates.csv", index=False, lineterminator="\n")
    manifest.to_csv(args.output / "signal-manifest.csv", index=False, lineterminator="\n")
    coverage.to_csv(args.output / "coverage-detail.csv", index=False, lineterminator="\n")
    estimates.to_csv(args.output / "download-estimate.csv", index=False, lineterminator="\n")
    payload = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "session_count": len(days),
        "spot_sessions": spot_days,
        "overlap_sessions": overlap_days,
        "coverage_summary": summary,
        "reconstruction": recon_status,
        "clock_status": "UNRESOLVED_SOURCE",
        "gate_1": "HOLD",
    }
    (args.output / "summary.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    md = _render_markdown(
        start=start,
        end=end,
        session_count=len(days),
        spot_days=len(spot_days),
        overlap_days=len(overlap_days),
        summary=summary,
        estimates=estimates,
        manifest=manifest,
        reconstruction_status=recon_status,
    )
    (args.output / "phase1-report.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
