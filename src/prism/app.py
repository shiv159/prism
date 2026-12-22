"""Unified Prism MVP CLI: offline backtest comparison, offline export, guarded sandbox paper.

No live execution mode or --live flag exists in this CLI.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
from dataclasses import replace
import json
import math
from pathlib import Path
import sys
from typing import Any

import pandas as pd

from prism.backtest.portfolio import (
    _merge_partition_summaries,
    compare_exit_modes,
    run_independent_backtests,
    run_portfolio_backtest,
)
from prism.backtest.reporting import build_comparison_report, format_comparison_table, write_run_artifacts
from prism.core.context import source_revision_and_hashes
from prism.core.registry import (
    build_strategy_instance as _build_strategy_instance,
    load_strategy_registry,
    strategy_fingerprint,
)


def _write_json(content: str, out_path: str | None) -> None:
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    else:
        print(content)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prism",
        description="Prism MVP: NIFTY options research, offline export, and sandbox-only Analyzer CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dl = sub.add_parser(
        "download", help="Resume validated 30-day historical data windows into DuckDB."
    )
    p_dl.add_argument("--db", required=True)
    p_dl.add_argument("--start", required=True, help="Inclusive IST start date (YYYY-MM-DD).")
    p_dl.add_argument("--end", required=True, help="Inclusive IST end date (YYYY-MM-DD).")
    p_dl.add_argument("--band", type=int, default=10)
    p_dl.add_argument("--underlying", default="NIFTY")

    p_bt = sub.add_parser(
        "backtest", help="Run independent offline multi-strategy comparison."
    )
    p_bt.add_argument("--config", default="config/strategies.yaml")
    p_bt.add_argument("--prepared", default=None, help="Prepared manifest.json from 'data prepare'.")
    p_bt.add_argument("--db", default=None, help="Read-only DuckDB market database path.")
    p_bt.add_argument("--start", default=None, help="Inclusive IST start date (YYYY-MM-DD) for --db mode.")
    p_bt.add_argument("--end", default=None, help="Inclusive IST end date (YYYY-MM-DD) for --db mode.")
    p_bt.add_argument(
        "--expiry-registry",
        default=None,
        help="Optional independent dated expiry registry CSV to cross-check --db runs.",
    )
    p_bt.add_argument(
        "--exit-mode",
        choices=("premium", "spot", "dual"),
        default="premium",
        help="Replay exit model (default: premium).",
    )
    p_bt.add_argument(
        "--strategies",
        default=None,
        help="Comma-separated nonempty subset of registered strategy IDs (used with --prepared).",
    )
    p_bt.add_argument("--spot-csv", default=None)
    p_bt.add_argument("--options-csv", default=None)
    p_bt.add_argument(
        "--expiry", default=None, help="Verified dated expiry ISO string (YYYY-MM-DD) for CSV mode."
    )
    p_bt.add_argument("--capital", type=float, default=None)
    p_bt.add_argument("--slippage-ticks", type=int, default=None)
    p_bt.add_argument("--expected-sessions", type=int, default=None)
    p_bt.add_argument("--min-trades", type=int, default=30)
    p_bt.add_argument("--out", default=None)

    p_run = sub.add_parser(
        "run",
        help="Run one qualified strategy configuration in OpenAlgo Strategy RMS sandbox.",
    )
    p_run.add_argument("--config", default="config/strategies.yaml")
    p_run.add_argument("--strategy", required=True)
    p_run.add_argument("--ce-rms-id", type=int, required=True)
    p_run.add_argument("--pe-rms-id", type=int, required=True)
    p_run.add_argument("--mode", default="sandbox", help="Execution mode (sandbox only; live refused).")
    p_run.add_argument("--expiry", default=None, help="Expected expiry date YYYY-MM-DD.")
    p_run.add_argument("--data-dir", default=None, help="Runtime state/artifacts directory outside Git.")

    p_sh = sub.add_parser(
        "shadow",
        help="Run zero-order parallel shadow observation over recorded JSONL events.",
    )
    p_sh.add_argument("--config", default="config/strategies.yaml")
    p_sh.add_argument("--events-jsonl", required=True)
    p_sh.add_argument("--expiry", required=True)
    p_sh.add_argument("--capital", type=float, default=None)
    p_sh.add_argument("--slippage-ticks", type=int, default=None)
    p_sh.add_argument(
        "--record-out",
        default=None,
        help="Optional JSONL path to re-record normalized observations.",
    )
    p_sh.add_argument("--out", default=None)

    p_pa = sub.add_parser(
        "paper",
        help="Check OpenAlgo Analyzer isolation only. Does not start a session.",
    )
    p_pa.add_argument("--config", default="config/strategies.yaml")
    p_pa.add_argument("--strategy-id", required=True)
    p_pa.add_argument("--expiry", required=True)
    p_pa.add_argument(
        "--openalgo-dir",
        default=None,
        help="Path to local isolated OpenAlgo checkout for static isolation verification.",
    )
    p_pa.add_argument(
        "--authorize-sandbox-orders",
        action="store_true",
        help="Explicitly authorize sandbox-only Analyzer order submission (required).",
    )

    p_data = sub.add_parser("data", help="Read-only historical data preparation utilities.")
    data_sub = p_data.add_subparsers(dest="data_command", required=True)
    p_prep = data_sub.add_parser(
        "prepare",
        help="Read-only planning manifest, coverage report, and missing-window estimate.",
    )
    p_prep.add_argument("--database", required=True)
    p_prep.add_argument("--start", required=True, help="Inclusive IST start date (YYYY-MM-DD).")
    p_prep.add_argument("--end", required=True, help="Inclusive IST end date (YYYY-MM-DD).")
    p_prep.add_argument("--config", default="config/strategies.yaml")
    p_prep.add_argument("--expiry-registry", default=None)
    p_prep.add_argument("--contract-terms", default=None)
    p_prep.add_argument("--out", required=True, help="Fresh output directory (must not exist).")

    p_cmp = sub.add_parser("compare", help="Display comparison summary from a completed run directory.")
    p_cmp.add_argument("--run", required=True, help="Completed run directory containing comparison.json.")
    p_cmp.add_argument("--json", action="store_true", help="Emit raw JSON instead of concise table.")

    p_exp = sub.add_parser("export", help="Export one tested strategy from a run directory offline.")
    p_exp.add_argument("--run", required=True, help="Completed run directory.")
    p_exp.add_argument("--strategy", required=True, help="Single strategy ID to export.")
    p_exp.add_argument("--out", required=True, help="Fresh release output directory.")
    return parser


def _sha256_file(path: Path) -> str:
    from hashlib import sha256

    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_calendar_months(start_dt: date, end_dt: date):
    import calendar as _cal

    y, m = start_dt.year, start_dt.month
    while (y, m) <= (end_dt.year, end_dt.month):
        m_start = max(start_dt, date(y, m, 1))
        last_day = _cal.monthrange(y, m)[1]
        m_end = min(end_dt, date(y, m, last_day))
        yield f"{y:04d}-{m:02d}", m_start, m_end
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1


def _cmd_backtest_prepared(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta
    import duckdb
    from prism.core.decisions import IST, ts_to_ist_date
    from prism.data.contract_planner import (
        build_verified_option_view, expected_sessions, session_contracts,
        load_contract_terms,
        load_expiry_registry,
    )

    if args.spot_csv or args.options_csv or args.expiry:
        print("Cannot mix --prepared with --spot-csv/--options-csv/--expiry.", file=sys.stderr)
        return 2
    if not args.out:
        print("--out <new-run-dir> is required with --prepared.", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    if out_dir.exists():
        print(f"Run directory already exists: {out_dir}", file=sys.stderr)
        return 2

    manifest_path = Path(args.prepared)
    if not manifest_path.is_file():
        print(f"Prepared manifest not found: {manifest_path}", file=sys.stderr)
        return 2
    prep = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Verify input integrity before running.
    cfg_path = Path(prep["config_path"]) if prep.get("config_path") else Path(args.config)
    if not cfg_path.is_file():
        print(f"Config not found: {cfg_path}", file=sys.stderr)
        return 2
    if prep.get("config_sha256") and _sha256_file(cfg_path) != prep["config_sha256"]:
        print("Config SHA-256 drift vs prepared manifest.", file=sys.stderr)
        return 2
    db_path = Path(prep["database_path"])
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 2
    if prep.get("database_sha256") and _sha256_file(db_path) != prep["database_sha256"]:
        print("Database SHA-256 drift vs prepared manifest.", file=sys.stderr)
        return 2

    src_meta = source_revision_and_hashes()
    if (not prep.get("config_sha256") or not prep.get("database_sha256")
            or src_meta["code_fingerprint"] != prep.get("code_fingerprint")):
        print("Missing snapshot hashes or source drift. Prepare again.", file=sys.stderr)
        return 2
    for key in ("expiry_registry", "contract_terms"):
        path = prep.get(key + "_path")
        digest = prep.get(key + "_sha256")
        if path or digest:
            if not path or not Path(path).is_file() or _sha256_file(Path(path)) != digest:
                print(f"{key} evidence drift. Prepare again.", file=sys.stderr)
                return 2
    cfg = load_strategy_registry(cfg_path)
    if args.strategies:
        wanted = [s.strip() for s in args.strategies.split(",") if s.strip()]
        if not wanted or len(set(wanted)) != len(wanted):
            print("--strategies must be a nonempty list of registered IDs.", file=sys.stderr)
            return 2
        by_id = {d.id: d for d in cfg.strategies}
        unknown = [wid for wid in wanted if wid not in by_id]
        if unknown:
            print(f"Unknown strategy ID(s): {unknown}", file=sys.stderr)
            return 2
        selected_defs = [by_id[wid] for wid in wanted]
    else:
        selected_defs = list(cfg.strategies)

    capital = float(args.capital) if args.capital is not None else cfg.capital
    slippage_ticks = (
        int(args.slippage_ticks)
        if args.slippage_ticks is not None
        else int(cfg.execution.get("slippage_ticks", 2))
    )
    brokerage = float(cfg.execution.get("brokerage_per_order", 20))

    if not math.isfinite(capital) or capital <= 0 or slippage_ticks < 0:
        print("Invalid capital or slippage override.", file=sys.stderr)
        return 2
    start_dt = date.fromisoformat(prep["start_date"])
    end_dt = date.fromisoformat(prep["end_date"])
    grids = expected_sessions(start_dt, end_dt)
    if (not grids or list(grids) != prep.get("expected_sessions")
            or args.expected_sessions not in (None, len(grids))):
        print("Calendar mismatch. Prepare again.", file=sys.stderr)
        return 2
    evidence_ok = bool(
        prep.get("evidence_complete")
        and prep.get("expiry_registry_path")
        and prep.get("contract_terms_path")
    )
    reg = load_expiry_registry(prep["expiry_registry_path"]) if evidence_ok else {}
    terms = load_contract_terms(prep["contract_terms_path"]) if evidence_ok else None

    contracts = session_contracts(reg, terms, grids)
    if evidence_ok and len(contracts) != len(grids):
        print("Incomplete session terms", file=sys.stderr)
        return 1
    dated = {day: item[:2] for day, item in contracts.items()}
    effective_execution = dict(cfg.execution, slippage_ticks=slippage_ticks)
    # Stream one calendar month per read-only DuckDB query to keep 5-year memory bounded.
    bound_map = {d.id: _build_strategy_instance(d, "UNBOUND", brokerage) for d in selected_defs}
    parts_by_id: dict[str, list] = {d.id: [] for d in selected_defs}
    running_cash = {d.id: capital for d in selected_defs}
    running_peak = {d.id: capital for d in selected_defs}
    prior_spot_tail: dict[str, pd.DataFrame | None] = {d.id: None for d in selected_defs}
    stopped: dict[str, bool] = {d.id: False for d in selected_defs}
    empty_opts = pd.DataFrame(
        columns=["ts", "underlying", "expiry", "strike", "opt_type", "open", "high", "low", "close", "volume", "fill_source", "estimated"]
    )
    months_queried = 0

    with duckdb.connect(str(db_path), read_only=True) as con:
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        has_opt_table = "opt_rolling_1m" in tables
        warm_start = date.fromisoformat(prep["warm_start"])
        if warm_start < start_dt:
            warm_grids = expected_sessions(warm_start, start_dt - timedelta(days=1))
            warm = con.execute(
                "SELECT ts, open, high, low, close, volume FROM index_1m WHERE underlying='NIFTY' "
                "AND ts>=? AND ts<? ORDER BY ts",
                [min(g.start for g in warm_grids.values()), min(g.start for g in grids.values())],
            ).df()
            warm = warm[warm.ts.isin([t for grid in warm_grids.values() for t in grid])]
            prior_spot_tail = dict.fromkeys(prior_spot_tail, warm)
        for month_key, m_start, m_end in _iter_calendar_months(start_dt, end_dt):
            if all(stopped.values()):
                break
            m_start_ts = int(datetime.combine(m_start, datetime.min.time(), tzinfo=IST).timestamp())
            m_end_ts = int(datetime.combine(m_end + timedelta(days=1), datetime.min.time(), tzinfo=IST).timestamp()) - 1
            m_spot = con.execute(
                "SELECT ts, open, high, low, close, volume FROM index_1m "
                "WHERE underlying = 'NIFTY' AND ts BETWEEN ? AND ? ORDER BY ts",
                [m_start_ts, m_end_ts],
            ).df()
            months_queried += 1
            minutes = [t for day, grid in grids.items() if day.startswith(month_key) for t in grid]
            m_spot = m_spot[m_spot.ts.isin(minutes)]
            if evidence_ok and m_spot.ts.tolist() != minutes:
                print("Invalid prepared Spot grid", file=sys.stderr)
                return 1
            if m_spot.empty:
                continue

            if evidence_ok and has_opt_table:
                m_raw_opt = con.execute(
                    "SELECT underlying, expiry_flag, expiry_code, rel_strike, opt_type, ts, "
                    "strike, spot, open, high, low, close, volume, iv, oi "
                    "FROM opt_rolling_1m WHERE underlying = 'NIFTY' AND ts BETWEEN ? AND ? ORDER BY ts",
                    [m_start_ts, m_end_ts],
                ).df()
                flags = {t: contracts[day][2] for day, grid in grids.items()
                         if day.startswith(month_key) for t in grid}
                m_raw_opt = m_raw_opt[(m_raw_opt.expiry_code == 1)
                                      & (m_raw_opt.expiry_flag == m_raw_opt.ts.map(flags))]
                m_opts, _ = build_verified_option_view(
                    m_raw_opt, m_spot, expiry_registry=reg, contract_terms=terms, strict=True
                )
            else:
                m_opts = empty_opts

            m_dates = sorted({ts_to_ist_date(int(t)) for t in m_spot["ts"]})
            for d in selected_defs:
                if stopped[d.id]:
                    continue
                bound = bound_map[d.id]
                part = run_portfolio_backtest(
                    m_spot,
                    m_opts,
                    [bound],
                    capital=running_cash[d.id],
                    slippage_ticks=slippage_ticks,
                    run_id=f"{out_dir.name}:{d.id}:{month_key}",
                    initial_peak=running_peak[d.id],
                    prior_spot_history=prior_spot_tail[d.id],
                    session_terms=dated if evidence_ok else None,
                    exit_mode=args.exit_mode,
                )
                parts_by_id[d.id].append(part)
                running_cash[d.id] = float(part.closing_wealth)
                if part.equity_curve:
                    running_peak[d.id] = max(running_peak[d.id], max(eq for _, eq in part.equity_curve))
                prior_n = int(getattr(getattr(bound, "requirements", None), "prior_trading_sessions", 0))
                if prior_n > 0:
                    keep_dates = set(m_dates[-prior_n:])
                    prior_spot_tail[d.id] = m_spot.loc[
                        [ts_to_ist_date(int(t)) in keep_dates for t in m_spot["ts"]]
                    ].reset_index(drop=True)
                if part.session_incomplete:
                    stopped[d.id] = True

    summaries = {}
    for d in selected_defs:
        bound = bound_map[d.id]
        if parts_by_id[d.id]:
            summaries[d.id] = _merge_partition_summaries(
                parts_by_id[d.id],
                [bound],
                capital=capital,
                run_id=f"{out_dir.name}:{d.id}",
            )
        else:
            summaries[d.id] = run_portfolio_backtest(
                pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"]),
                empty_opts,
                [bound],
                capital=capital,
                slippage_ticks=slippage_ticks,
                run_id=f"{out_dir.name}:{d.id}",
            )

    if not evidence_ok:
        for summary in summaries.values():
            summary.data_quality["coverage_gaps"] = summary.data_quality.get("coverage_gaps", 0) + 1
    report = build_comparison_report(
        summaries,
        definitions={d.id: d for d in selected_defs},
        expected_sessions=len(grids),
        min_trades_for_decision=args.min_trades,
        slippage_ticks=slippage_ticks,
    )
    complete = evidence_ok and all(r.decision_status != "INCOMPLETE" for r in report.strategies.values())
    run_manifest = {
        "schema_version": 1,
        "run_id": out_dir.name,
        "prepared_manifest_path": str(manifest_path),
        "prepared_status": prep.get("status"),
        "evidence_complete": complete,
        "offline_only": True,
        "execution": effective_execution,
        "expiry_registry_sha256": prep.get("expiry_registry_sha256"),
        "contract_terms_sha256": prep.get("contract_terms_sha256"),
        "monthly_sql_reads": True,
        "months_queried": months_queried,
        "config_path": str(cfg_path),
        "config_sha256": _sha256_file(cfg_path),
        "database_sha256": prep.get("database_sha256"),
        "start_date": prep.get("start_date"),
        "end_date": prep.get("end_date"),
        "capital": capital,
        "slippage_ticks": slippage_ticks,
        "strategies": [
            {
                "id": d.id,
                "version": d.version,
                "kind": d.kind,
                "fingerprint": strategy_fingerprint(d, effective_execution),
            }
            for d in selected_defs
        ],
        "git_revision": src_meta["git_revision"],
        "src_dirty": src_meta["src_dirty"],
        "code_fingerprint": src_meta["code_fingerprint"],
        "source_files": src_meta["source_files"],
        "live_enabled": False,
    }
    write_run_artifacts(out_dir, report, manifest=run_manifest, summaries=summaries)
    print(format_comparison_table(report.to_dict()))
    return 0 if complete else 1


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


def _cmd_backtest_db(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta
    import duckdb
    from prism.core.decisions import IST, ts_to_ist_date
    from prism.data.expiry_map import build_option_view, cross_check_contracts, session_contracts

    if args.prepared or args.spot_csv or args.options_csv or args.expiry:
        print("Cannot mix --db with --prepared or CSV options.", file=sys.stderr)
        return 2
    if not (args.start and args.end and args.out):
        print("--start, --end, and --out are required with --db.", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    if out_dir.exists():
        print(f"Run directory already exists: {out_dir}", file=sys.stderr)
        return 2
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 2
    try:
        start_dt = date.fromisoformat(args.start)
        end_dt = date.fromisoformat(args.end)
    except ValueError as exc:
        print(f"Invalid date: {exc}", file=sys.stderr)
        return 2
    if end_dt < start_dt:
        print("end date precedes start date.", file=sys.stderr)
        return 2

    cfg_path = Path(args.config)
    cfg = load_strategy_registry(cfg_path)
    capital = float(args.capital) if args.capital is not None else cfg.capital
    slippage_ticks = (
        int(args.slippage_ticks)
        if args.slippage_ticks is not None
        else int(cfg.execution.get("slippage_ticks", 2))
    )
    if not math.isfinite(capital) or capital <= 0 or slippage_ticks < 0:
        print("Invalid capital or slippage override.", file=sys.stderr)
        return 2
    brokerage = float(cfg.execution.get("brokerage_per_order", 20))
    start_ts = int(datetime.combine(start_dt, datetime.min.time(), tzinfo=IST).timestamp())
    end_ts = int(datetime.combine(end_dt + timedelta(days=1), datetime.min.time(), tzinfo=IST).timestamp()) - 1

    with duckdb.connect(str(db_path), read_only=True) as con:
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        spot_df = (
            con.execute(
                "SELECT ts, open, high, low, close, volume FROM index_1m "
                "WHERE underlying = 'NIFTY' AND ts BETWEEN ? AND ? ORDER BY ts",
                [start_ts, end_ts],
            ).df()
            if "index_1m" in tables
            else pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
        )
        raw_opt = (
            con.execute(
                "SELECT underlying, expiry_flag, expiry_code, rel_strike, opt_type, ts, "
                "strike, spot, open, high, low, close, volume, iv, oi "
                "FROM opt_rolling_1m WHERE underlying = 'NIFTY' AND ts BETWEEN ? AND ? ORDER BY ts",
                [start_ts, end_ts],
            ).df()
            if "opt_rolling_1m" in tables
            else pd.DataFrame()
        )

    contracts = session_contracts(start_dt, end_dt)
    reg_sha: str | None = None
    if args.expiry_registry:
        reg_path = Path(args.expiry_registry)
        if not reg_path.is_file():
            print(f"Expiry registry not found: {reg_path}", file=sys.stderr)
            return 2
        try:
            contracts = cross_check_contracts(contracts, pd.read_csv(reg_path))
        except ValueError as exc:
            print(f"Expiry registry verification failed: {exc}", file=sys.stderr)
            return 2
        reg_sha = _sha256_file(reg_path)

    # Pre-filter dual WEEK/MONTH downloads to active expiry_code=1 & session's active flag.
    active_opt = raw_opt
    non_active_rows = 0
    if not raw_opt.empty and contracts:
        flag_map = {d: sc.expiry_flag for d, sc in contracts.items()}
        sess_series = raw_opt["ts"].map(lambda t: ts_to_ist_date(int(t)))
        active_flag_series = sess_series.map(flag_map)
        keep_mask = (raw_opt["expiry_code"].astype(int) == 1) & (
            raw_opt["expiry_flag"].astype(str).str.upper() == active_flag_series
        )
        non_active_rows = int((~keep_mask).sum())
        active_opt = raw_opt.loc[keep_mask].reset_index(drop=True)

    opts_view, opt_audit = build_option_view(active_opt, spot_df, contracts)
    opt_audit["non_active_series_rows_filtered"] = non_active_rows
    session_terms = {d: (sc.expiry.isoformat(), sc.strike_step) for d, sc in contracts.items()}
    default_expiry = next(iter(contracts.values())).expiry.isoformat() if contracts else "UNSPECIFIED"
    strategies = [_build_strategy_instance(d, default_expiry, brokerage) for d in cfg.strategies]
    sens_raw = compare_exit_modes(
        spot_df,
        opts_view,
        strategies,
        capital=capital,
        slippage_ticks=slippage_ticks,
        run_id=out_dir.name,
        session_terms=session_terms,
    )
    primary_key = {
        "premium": "premium_stop_first",
        "spot": "spot_baseline",
        "dual": "dual_exit_research",
    }[args.exit_mode]
    summaries = sens_raw[primary_key]
    if not opt_audit.get("verified"):
        for summ in summaries.values():
            summ.data_quality["coverage_gaps"] = summ.data_quality.get("coverage_gaps", 0) + 1

    sensitivity = {
        label: {
            name: {
                "net_pnl": round(s.net_pnl, 2),
                "trades": len(s.all_trades),
                "ambiguity_count": int(s.data_quality.get("ambiguity_count", 0)),
                "exit_mode": s.data_quality.get("exit_mode"),
                "fill_priority": s.data_quality.get("fill_priority"),
            }
            for name, s in by_name.items()
        }
        for label, by_name in sens_raw.items()
    }

    report = build_comparison_report(
        summaries,
        definitions={d.id: d for d in cfg.strategies},
        expected_sessions=len(contracts),
        min_trades_for_decision=args.min_trades,
        slippage_ticks=slippage_ticks,
    )
    src_meta = source_revision_and_hashes()
    effective_execution = dict(cfg.execution, slippage_ticks=slippage_ticks)
    db_sha = _sha256_file(db_path)
    cfg_sha = _sha256_file(cfg_path)
    run_manifest = {
        "schema_version": 2,
        "run_id": out_dir.name,
        "config_path": str(cfg_path),
        "config_sha256": cfg_sha,
        "database_sha256": db_sha,
        "expiry_registry_sha256": reg_sha,
        "input_fingerprints": {
            "database_sha256": db_sha,
            "config_sha256": cfg_sha,
            "expiry_registry_sha256": reg_sha,
        },
        "execution": effective_execution,
        "strategies": [
            {
                "id": d.id,
                "version": d.version,
                "kind": d.kind,
                "fingerprint": strategy_fingerprint(d, effective_execution),
            }
            for d in cfg.strategies
        ],
        "start_date": args.start,
        "end_date": args.end,
        "capital": capital,
        "slippage_ticks": slippage_ticks,
        "exit_mode": args.exit_mode,
        "fill_priority": "stop_first",
        "evidence_verified": bool(opt_audit.get("verified")),
        "git_revision": src_meta["git_revision"],
        "code_fingerprint": src_meta["code_fingerprint"],
        "source_files": src_meta["source_files"],
        "offline_only": True,
        "live_enabled": False,
    }
    write_run_artifacts(out_dir, report, manifest=run_manifest, summaries=summaries)
    (out_dir / "sensitivity.json").write_text(json.dumps(sensitivity, indent=2, sort_keys=True), encoding="utf-8")
    print(format_comparison_table(report.to_dict()))
    complete = bool(opt_audit.get("verified")) and all(
        r.decision_status != "INCOMPLETE" for r in report.strategies.values()
    )
    return 0 if complete else 1


def _cmd_backtest(args: argparse.Namespace) -> int:
    if args.db:
        return _cmd_backtest_db(args)
    if args.prepared:
        return _cmd_backtest_prepared(args)
    if not (args.spot_csv and args.options_csv and args.expiry):
        print(
            "Provide either --prepared <manifest.json> --out <dir> or all of --spot-csv --options-csv --expiry.",
            file=sys.stderr,
        )
        return 2
    cfg = load_strategy_registry(args.config)
    date.fromisoformat(args.expiry)
    capital = float(args.capital) if args.capital is not None else cfg.capital
    slippage_ticks = (
        int(args.slippage_ticks)
        if args.slippage_ticks is not None
        else int(cfg.execution.get("slippage_ticks", 2))
    )
    spot_df = pd.read_csv(args.spot_csv)
    opts_df = pd.read_csv(args.options_csv)
    brokerage = float(cfg.execution.get("brokerage_per_order", 20))
    strategies = [
        _build_strategy_instance(d, args.expiry, brokerage) for d in cfg.strategies
    ]
    summaries = run_independent_backtests(
        spot_df,
        opts_df,
        strategies,
        capital=capital,
        slippage_ticks=slippage_ticks,
        exit_mode=args.exit_mode,
    )
    report = build_comparison_report(
        summaries,
        definitions={d.id: replace(d, expiry_policy="explicit_date") for d in cfg.strategies},
        expected_sessions=args.expected_sessions,
        min_trades_for_decision=args.min_trades,
        slippage_ticks=slippage_ticks,
    )
    _write_json(report.to_json(indent=2), args.out)
    return 0


def _cmd_shadow(_args: argparse.Namespace) -> int:
    print(
        "The legacy 'shadow' CLI command has been retired in Option B Lite. "
        "Use offline 'backtest' replay for historical strategy comparison, or "
        "supervised sandbox Analyzer verification via 'paper' audit.",
        file=sys.stderr,
    )
    return 2


def _cmd_paper(args: argparse.Namespace) -> int:
    if not args.authorize_sandbox_orders:
        print(
            "Refusing paper execution: pass --authorize-sandbox-orders explicitly. Live execution is disabled.",
            file=sys.stderr,
        )
        return 2
    cfg = load_strategy_registry(args.config)
    date.fromisoformat(args.expiry)
    matches = [s for s in cfg.strategies if s.id == args.strategy_id]
    if len(matches) != 1:
        print(f"Unknown strategy-id {args.strategy_id!r}", file=sys.stderr)
        return 2
    if not args.openalgo_dir:
        print(
            "Refusing paper execution: --openalgo-dir is required for isolation audit.",
            file=sys.stderr,
        )
        return 2
    from prism.live.isolation import audit_openalgo

    iso = audit_openalgo(args.openalgo_dir)
    if not iso.isolated:
        print(f"Isolation audit failed: {'; '.join(iso.failures)}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "isolation_check_passed",
                "mode": "sandbox",
                "live_enabled": False,
                "strategy_id": args.strategy_id,
                "expiry": args.expiry,
                "isolation_fingerprint": iso.config_fingerprint,
                "session_started": False,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    from prism.export import export_strategy

    try:
        manifest_path = export_strategy(Path(args.run), args.strategy, Path(args.out))
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"status": "exported", "manifest": str(manifest_path), "live_enabled": False}, indent=2))
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    cmp_path = run_dir / "comparison.json"
    if not cmp_path.is_file():
        print(f"compare failed: missing {cmp_path}", file=sys.stderr)
        return 2
    payload = json.loads(cmp_path.read_text(encoding="utf-8"))
    cov_path = run_dir / "coverage.json"
    sens_path = run_dir / "sensitivity.json"
    cov = json.loads(cov_path.read_text(encoding="utf-8")) if cov_path.is_file() else None
    sens = json.loads(sens_path.read_text(encoding="utf-8")) if sens_path.is_file() else None
    if args.json:
        out_obj = dict(payload)
        if cov is not None:
            out_obj["coverage"] = cov
        if sens is not None:
            out_obj["sensitivity"] = sens
        print(json.dumps(out_obj, indent=2, sort_keys=True))
    else:
        print(format_comparison_table(payload))
        if cov is not None:
            print("Coverage:")
            for name in sorted(cov):
                c = cov[name]
                print(
                    f"  {name}: complete={c.get('complete_sessions', '?')}/{c.get('expected_sessions', '?')} "
                    f"gaps={c.get('coverage_gaps', 0)} ambiguity={c.get('ambiguity_count', 0)}"
                )
        if sens is not None:
            print("Sensitivity:")
            for label in sorted(sens):
                summary_str = ", ".join(
                    f"{s}={float(vals.get('net_pnl', 0.0)):.2f}"
                    for s, vals in sorted(sens[label].items())
                )
                print(f"  {label}: {summary_str}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    if str(args.mode).strip().lower() != "sandbox":
        print(f"Refusing non-sandbox mode {args.mode!r}: live execution is disabled.", file=sys.stderr)
        return 2
    if int(args.ce_rms_id) <= 0 or int(args.pe_rms_id) <= 0 or int(args.ce_rms_id) == int(args.pe_rms_id):
        print("Invalid RMS IDs: --ce-rms-id and --pe-rms-id must be distinct positive integers.", file=sys.stderr)
        return 2
    if not args.expiry:
        print("run refused: --expiry YYYY-MM-DD is required for post-start contract verification.", file=sys.stderr)
        return 2
    try:
        date.fromisoformat(args.expiry)
    except ValueError as exc:
        print(f"Invalid --expiry: {exc}", file=sys.stderr)
        return 2
    print(
        "Refusing unattached sandbox run: live market-data feed adapter and clock are pending Gate 4B.",
        file=sys.stderr,
    )
    return 2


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
    if args.command == "download":
        return _cmd_download(args)
    if args.command == "data" and args.data_command == "prepare":
        return _cmd_data_prepare(args)
    if args.command == "compare":
        return _cmd_compare(args)
    if args.command == "export":
        return _cmd_export(args)
    if args.command == "backtest":
        return _cmd_backtest(args)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "shadow":
        return _cmd_shadow(args)
    if args.command == "paper":
        return _cmd_paper(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
