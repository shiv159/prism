"""MVP performance, risk, data-quality, daily reconciliation, and comparison reporting.

No direct openalgo imports; relies strictly on outputs from prism.backtest.portfolio.
Never enables live execution.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from typing import Any, Literal

from prism.backtest.portfolio import PortfolioSummary
from prism.core.decisions import IST

DecisionStatus = Literal["INCOMPLETE", "INCONCLUSIVE", "REJECT", "CANDIDATE"]


@dataclass(frozen=True)
class StrategyReport:
    run_id: str
    strategy: str
    strategy_version: str
    parameters: dict[str, Any]
    metadata: dict[str, Any]
    decision_status: DecisionStatus
    decision_reasons: list[str]
    live_enabled: bool
    data_quality: dict[str, Any]
    performance: dict[str, Any]
    risk: dict[str, Any]
    daily_reconciliation: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    decisions: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ComparisonReport:
    strategies: dict[str, StrategyReport]
    ranking: list[dict[str, Any]] | None
    ranking_refused_reason: str | None
    live_enabled: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategies": {k: v.to_dict() for k, v in self.strategies.items()},
            "ranking": self.ranking,
            "ranking_refused_reason": self.ranking_refused_reason,
            "live_enabled": False,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, default=str)


def _compute_drawdown_stats(equity_curve: list[tuple[int, float]], capital: float) -> dict[str, Any]:
    if not equity_curve:
        return {
            "max_drawdown_rupees": 0.0,
            "max_drawdown_pct": 0.0,
            "recovery_duration_bars": 0,
        }
    peak = float(capital)
    max_dd_rs = 0.0
    max_dd_pct = 0.0
    underwater = 0
    max_recovery_bars = 0
    for _, eq in equity_curve:
        val = float(eq)
        if val >= peak:
            peak = val
            if underwater > max_recovery_bars:
                max_recovery_bars = underwater
            underwater = 0
        else:
            underwater += 1
            dd_rs = peak - val
            dd_pct = (dd_rs / peak * 100.0) if peak > 0.0 else 0.0
            if dd_rs > max_dd_rs:
                max_dd_rs = dd_rs
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
    if underwater > max_recovery_bars:
        max_recovery_bars = underwater
    return {
        "max_drawdown_rupees": round(max_dd_rs, 2),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "recovery_duration_bars": max_recovery_bars,
        "unrecovered_peak": underwater > 0,
    }


def _compute_max_losing_streak(trades: list[dict[str, Any]]) -> int:
    streak = 0
    best = 0
    for t in trades:
        if float(t["net_pnl"]) <= 0.0:
            streak += 1
            best = max(best, streak)
        else:
            streak = 0
    return best


def _monthly_returns(trades: list[dict[str, Any]]) -> dict[str, float]:
    buckets: dict[str, float] = {}
    for t in trades:
        day_str = str(t.get("session_date") or "")
        if not day_str and "exit_ts" in t:
            day_str = datetime.fromtimestamp(int(t["exit_ts"]), tz=timezone.utc).astimezone(IST).date().isoformat()
        month_key = day_str[:7] if len(day_str) >= 7 else "unknown"
        buckets[month_key] = round(buckets.get(month_key, 0.0) + float(t["net_pnl"]), 2)
    return buckets


def _annual_returns(trades: list[dict[str, Any]]) -> dict[str, float]:
    buckets: dict[str, float] = {}
    for t in trades:
        day_str = str(t.get("session_date") or "")
        if not day_str and "exit_ts" in t:
            day_str = datetime.fromtimestamp(int(t["exit_ts"]), tz=timezone.utc).astimezone(IST).date().isoformat()
        year_key = day_str[:4] if len(day_str) >= 4 else "unknown"
        buckets[year_key] = round(buckets.get(year_key, 0.0) + float(t["net_pnl"]), 2)
    return buckets


def _daily_pnl_map(trades: list[dict[str, Any]], reconciliation: list[dict[str, Any]]) -> dict[str, float]:
    days: dict[str, float] = {str(r["session_date"]): 0.0 for r in reconciliation}
    for t in trades:
        d = str(t.get("session_date", ""))
        if d:
            days[d] = round(days.get(d, 0.0) + float(t["net_pnl"]), 2)
    return days


def build_strategy_report(
    strategy_name: str,
    summary: PortfolioSummary,
    *,
    expected_sessions: int | None = None,
    strategy_version: str = "1.0",
    parameters: dict[str, Any] | None = None,
    variant_count: int = 1,
    expiry_policy: str = "nearest_verified",
    slippage_ticks: int | None = None,
    min_trades_for_decision: int = 30,
    max_daily_loss_limit: float | None = None,
    max_drawdown_rupees_limit: float | None = None,
) -> StrategyReport:
    """Build an auditable MVP performance report and decision classification for one strategy."""
    trades = list(summary.trades_by_strategy.get(strategy_name, summary.all_trades))
    capital = float(summary.opening_wealth)
    trade_count = len(trades)

    gross_pnl = round(sum(float(t["gross_pnl"]) for t in trades), 2)
    brokerage = round(sum(float(t.get("brokerage", 0.0)) for t in trades), 2)
    statutory = round(sum(float(t.get("statutory_charges", 0.0)) for t in trades), 2)
    total_charges = round(sum(float(t.get("cost", 0.0)) for t in trades), 2)
    slippage_embedded = round(sum(float(t.get("slippage_embedded", 0.0)) for t in trades), 2)
    net_pnl_trades = round(sum(float(t["net_pnl"]) for t in trades), 2)
    return_pct = round(net_pnl_trades / capital * 100.0, 4) if capital > 0.0 else None

    winners = [float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) > 0.0]
    losers = [float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) < 0.0]
    win_rate: float | None = round(len(winners) / trade_count * 100.0, 2) if trade_count > 0 else None
    avg_win: float | None = round(sum(winners) / len(winners), 2) if winners else None
    avg_loss: float | None = round(sum(losers) / len(losers), 2) if losers else None
    net_expectancy: float | None = round(net_pnl_trades / trade_count, 2) if trade_count > 0 else None
    sum_wins = sum(winners)
    sum_losses_abs = abs(sum(losers))
    profit_factor: float | None = (
        round(sum_wins / sum_losses_abs, 4) if sum_losses_abs > 0.0 else None
    )

    performance = {
        "capital_used": capital,
        "trade_count": trade_count,
        "gross_pnl": gross_pnl,
        "brokerage": brokerage,
        "statutory_charges": statutory,
        "total_charges": total_charges,
        "slippage_embedded": slippage_embedded,
        "net_pnl": net_pnl_trades,
        "return_pct": return_pct,
        "win_rate": win_rate,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "net_expectancy": net_expectancy,
        "profit_factor": profit_factor,
    }

    dd_stats = _compute_drawdown_stats(summary.equity_curve, capital)
    daily_pnl = _daily_pnl_map(trades, summary.daily_reconciliation)
    worst_day: float | None = min(daily_pnl.values()) if daily_pnl else None
    risk = {
        "worst_day": worst_day,
        "max_drawdown_rupees": dd_stats["max_drawdown_rupees"],
        "max_drawdown_pct": dd_stats["max_drawdown_pct"],
        "recovery_duration_bars": dd_stats["recovery_duration_bars"],
        "unrecovered_peak": dd_stats.get("unrecovered_peak", False),
        "monthly_returns": _monthly_returns(trades),
        "annual_returns": _annual_returns(trades),
        "max_losing_streak": _compute_max_losing_streak(trades),
        "daily_pnl": daily_pnl,
    }

    exp_sessions = summary.sessions_processed if expected_sessions is None else int(expected_sessions)
    complete_sessions = sum(
        1 for r in summary.daily_reconciliation if not r.get("unresolved_count") and not r.get("coverage_gaps")
    )
    dq = dict(summary.data_quality)
    dq["expected_sessions"] = exp_sessions
    dq["complete_sessions"] = complete_sessions
    dq["missing_sessions"] = max(0, exp_sessions - summary.sessions_processed)
    dq["unresolved_positions"] = len(summary.unresolved_positions)
    dq["real_closed_coverage_pct"] = summary.real_coverage_pct

    reasons: list[str] = []
    status: DecisionStatus
    if summary.session_incomplete or summary.unresolved_positions:
        status = "INCOMPLETE"
        reasons.append("unresolved_positions")
    elif dq.get("missed_entries") or dq.get("coverage_gaps"):
        status = "INCOMPLETE"
        reasons.append("incomplete_market_data")
    elif complete_sessions < exp_sessions:
        status = "INCOMPLETE"
        reasons.append(f"incomplete_sessions:{complete_sessions}/{exp_sessions}")
    elif max_daily_loss_limit is not None and worst_day is not None and worst_day <= -abs(max_daily_loss_limit):
        status = "REJECT"
        reasons.append(f"daily_loss_breached:{worst_day}<={-abs(max_daily_loss_limit)}")
    elif (
        max_drawdown_rupees_limit is not None
        and dd_stats["max_drawdown_rupees"] > abs(max_drawdown_rupees_limit)
    ):
        status = "REJECT"
        reasons.append(
            f"max_drawdown_breached:{dd_stats['max_drawdown_rupees']}>{abs(max_drawdown_rupees_limit)}"
        )
    elif trade_count < max(1, int(min_trades_for_decision)):
        status = "INCONCLUSIVE"
        reasons.append(f"insufficient_trades:{trade_count}<{int(min_trades_for_decision)}")
    elif net_expectancy is not None and net_expectancy <= 0.0:
        status = "REJECT"
        reasons.append(f"non_positive_expectancy:{net_expectancy}")
    else:
        status = "INCONCLUSIVE"
        reasons.append("holdout_and_stress_validation_required")

    dates = [str(r["session_date"]) for r in summary.daily_reconciliation]
    metadata = {
        "dates": dates,
        "capital": capital,
        "slippage_ticks": slippage_ticks,
        "variant_count": int(variant_count),
        "expiry_policy": expiry_policy,
        "risk_limits": {
            "max_daily_loss_limit": max_daily_loss_limit,
            "max_drawdown_rupees_limit": max_drawdown_rupees_limit,
            "min_trades_for_decision": int(min_trades_for_decision),
        },
    }

    return StrategyReport(
        run_id=summary.run_id or strategy_name,
        strategy=strategy_name,
        strategy_version=strategy_version,
        parameters=dict(parameters or {}),
        metadata=metadata,
        decision_status=status,
        decision_reasons=reasons,
        live_enabled=False,
        data_quality=dq,
        performance=performance,
        risk=risk,
        daily_reconciliation=list(summary.daily_reconciliation),
        trades=trades,
        decisions=list(summary.decisions),
    )


def build_comparison_report(
    summaries: dict[str, PortfolioSummary],
    *,
    definitions: dict[str, Any] | None = None,
    expected_sessions: int | None = None,
    min_trades_for_decision: int = 30,
    max_daily_loss_limit: float | None = None,
    max_drawdown_rupees_limit: float | None = None,
    variant_count: int = 1,
    slippage_ticks: int | None = None,
) -> ComparisonReport:
    """Compare independent strategy runs and refuse ranking whenever any run is INCOMPLETE."""
    reports: dict[str, StrategyReport] = {}
    for name, summary in summaries.items():
        definition = (definitions or {}).get(name)
        reports[name] = build_strategy_report(
            name,
            summary,
            expected_sessions=expected_sessions,
            min_trades_for_decision=min_trades_for_decision,
            strategy_version=definition.version if definition else "1.0",
            parameters=definition.parameters if definition else None,
            expiry_policy=getattr(definition, "expiry_policy", "nearest_verified"),
            max_daily_loss_limit=definition.max_daily_loss if definition else max_daily_loss_limit,
            max_drawdown_rupees_limit=max_drawdown_rupees_limit,
            variant_count=variant_count,
            slippage_ticks=slippage_ticks,
        )

    incomplete = [n for n, r in reports.items() if r.decision_status == "INCOMPLETE"]
    if not reports:
        return ComparisonReport(
            strategies={},
            ranking=None,
            ranking_refused_reason="no_strategies",
            live_enabled=False,
        )
    if incomplete:
        return ComparisonReport(
            strategies=reports,
            ranking=None,
            ranking_refused_reason=f"incomplete_strategies:{','.join(sorted(incomplete))}",
            live_enabled=False,
        )

    # Refuse cross-run ranking if dates, starting capital, slippage, snapshot, or code differ.
    compat_keys = {
        (
            tuple(r.metadata.get("dates") or ()),
            float(r.metadata.get("capital", 0.0)),
            r.metadata.get("slippage_ticks"),
            r.data_quality.get("snapshot_fingerprint"),
            r.data_quality.get("code_fingerprint"),
        )
        for r in reports.values()
    }
    if len(compat_keys) > 1:
        return ComparisonReport(
            strategies=reports,
            ranking=None,
            ranking_refused_reason="incompatible_run_inputs",
            live_enabled=False,
        )

    # Rank strictly eligible CANDIDATE strategies; never rank REJECT or INCONCLUSIVE ahead of them.
    candidates = [r for r in reports.values() if r.decision_status == "CANDIDATE"]
    if not candidates:
        return ComparisonReport(
            strategies=reports,
            ranking=None,
            ranking_refused_reason="no_eligible_candidates",
            live_enabled=False,
        )

    ordered = sorted(
        candidates,
        key=lambda r: (-float(r.performance["net_pnl"]), r.strategy),
    )
    ranking = [
        {
            "rank": idx + 1,
            "strategy": r.strategy,
            "net_pnl": r.performance["net_pnl"],
            "trade_count": r.performance["trade_count"],
            "decision_status": r.decision_status,
        }
        for idx, r in enumerate(ordered)
    ]
    return ComparisonReport(
        strategies=reports,
        ranking=ranking,
        ranking_refused_reason=None,
        live_enabled=False,
    )


def write_run_artifacts(
    run_dir,
    report: ComparisonReport,
    *,
    manifest: dict[str, Any],
    summaries: dict[str, PortfolioSummary] | None = None,
):
    """Write the complete immutable run directory schema; refuses existing directories."""
    import csv
    from pathlib import Path

    out = Path(run_dir)
    if out.exists():
        raise FileExistsError(f"Run directory already exists: {out}")
    out.mkdir(parents=True, exist_ok=False)

    from hashlib import sha256
    comparison = report.to_json(indent=2).encode()
    manifest = dict(manifest, comparison_sha256=sha256(comparison).hexdigest())
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str), encoding="utf-8")
    (out / "comparison.json").write_bytes(comparison)

    # decisions.jsonl
    with (out / "decisions.jsonl").open("w", encoding="utf-8") as fh:
        for strat_name in sorted(report.strategies):
            for dec in report.strategies[strat_name].decisions:
                fh.write(json.dumps(dec, sort_keys=True, default=str) + "\n")

    # trades.csv
    all_trades: list[dict[str, Any]] = []
    for strat_name in sorted(report.strategies):
        all_trades.extend(report.strategies[strat_name].trades)
    trade_cols = [
        "run_id", "decision_id", "order_link", "strategy", "strategy_version", "session_date", "underlying", "expiry",
        "decision_ts", "entry_ts", "exit_signal_ts", "exit_ts", "strike", "opt_type",
        "qty", "entry_price", "exit_price", "gross_pnl", "brokerage", "statutory_charges",
        "cost", "slippage_embedded", "net_pnl", "exit_reason", "delayed_bars",
        "entry_source", "exit_source", "estimated",
    ]
    with (out / "trades.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=trade_cols, extrasaction="ignore")
        writer.writeheader()
        for t in all_trades:
            writer.writerow(t)

    # daily.csv
    daily_rows: list[dict[str, Any]] = []
    for strat_name in sorted(report.strategies):
        for r in report.strategies[strat_name].daily_reconciliation:
            daily_rows.append({"strategy": strat_name, **r})
    daily_cols = [
        "strategy", "session_date", "opening_cash", "closing_cash", "reserved_capital",
        "gross_pnl", "charges", "net_pnl", "residual", "note_grouping_delta",
        "trades_closed", "open_qty", "unresolved_count", "coverage_gaps",
    ]
    with (out / "daily.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=daily_cols, extrasaction="ignore")
        writer.writeheader()
        for r in daily_rows:
            writer.writerow(r)

    # equity.csv
    eq_cols = [
        "strategy", "ts", "cash", "reserved", "marked_open",
        "accrued_charges", "equity", "peak", "drawdown_rupees", "drawdown_pct", "mark_missing",
    ]
    with (out / "equity.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=eq_cols, extrasaction="ignore")
        writer.writeheader()
        if summaries:
            for strat_name in sorted(summaries):
                summ = summaries[strat_name]
                if getattr(summ, "equity_rows", None):
                    for row in summ.equity_rows:
                        writer.writerow({"strategy": strat_name, **row})
                else:
                    peak = float(summ.opening_wealth)
                    for ts, eq in summ.equity_curve:
                        val = float(eq)
                        if val > peak:
                            peak = val
                        dd_rs = max(0.0, peak - val)
                        dd_pct = (dd_rs / peak * 100.0) if peak > 0.0 else 0.0
                        writer.writerow(
                            {
                                "strategy": strat_name,
                                "ts": ts,
                                "cash": "",
                                "reserved": "",
                                "marked_open": "",
                                "accrued_charges": "",
                                "equity": round(val, 2),
                                "peak": round(peak, 2),
                                "drawdown_rupees": round(dd_rs, 2),
                                "drawdown_pct": round(dd_pct, 4),
                                "mark_missing": False,
                            }
                        )

    # coverage.json
    cov = {name: rep.data_quality for name, rep in report.strategies.items()}
    (out / "coverage.json").write_text(json.dumps(cov, indent=2, sort_keys=True, default=str), encoding="utf-8")

    # run_manifest.json (code, YAML, lockfile, calendar/reference, input fingerprints, date range, fill assumptions)
    run_manifest = _enrich_run_manifest(manifest, report)
    (out / "run_manifest.json").write_text(
        json.dumps(run_manifest, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )

    # Standalone report.html (no external assets)
    (out / "report.html").write_text(
        render_html_report(report, manifest=run_manifest, summaries=summaries),
        encoding="utf-8",
    )
    return out


def _enrich_run_manifest(manifest: dict[str, Any], report: ComparisonReport) -> dict[str, Any]:
    from hashlib import sha256
    from pathlib import Path
    from prism.core.context import source_revision_and_hashes
    from prism.core.reference import reference

    enriched = dict(manifest)
    if "code_fingerprint" not in enriched:
        src_meta = source_revision_and_hashes()
        enriched.setdefault("git_revision", src_meta["git_revision"])
        enriched.setdefault("code_fingerprint", src_meta["code_fingerprint"])
    if "lockfile_sha256" not in enriched:
        lock_path = Path(__file__).resolve().parents[3] / "uv.lock"
        if lock_path.is_file():
            enriched["lockfile_sha256"] = sha256(lock_path.read_bytes()).hexdigest()
        else:
            enriched["lockfile_sha256"] = None
    if "reference_version" not in enriched:
        try:
            enriched["reference_version"] = reference.default_tables().version
        except Exception:
            enriched["reference_version"] = "unknown"
    enriched.setdefault("calendar_version", enriched.get("reference_version", "unknown"))
    enriched.setdefault("input_fingerprints", {})
    if "date_range" not in enriched:
        dates = sorted({d for rep in report.strategies.values() for d in (rep.metadata.get("dates") or ())})
        enriched["date_range"] = {"start": dates[0], "end": dates[-1]} if dates else None
    enriched.setdefault(
        "fill_assumptions",
        {
            "exit_mode": enriched.get("exit_mode", "premium"),
            "fill_priority": enriched.get("fill_priority", "stop_first"),
            "slippage_ticks": enriched.get("slippage_ticks", 2),
        },
    )
    enriched.setdefault("live_enabled", False)
    return enriched


def _svg_polyline(values: list[float], *, width: int = 640, height: int = 120, color: str = "#2563eb") -> str:
    if len(values) < 2:
        return "<svg width='640' height='40'></svg>"
    lo = min(values)
    hi = max(values)
    span = (hi - lo) if hi > lo else 1.0
    pts = []
    n = len(values) - 1
    for i, val in enumerate(values):
        x = 8.0 + (width - 16.0) * (i / n)
        y = (height - 8.0) - (height - 16.0) * ((val - lo) / span)
        pts.append(f"{x:.1f},{y:.1f}")
    return (
        f"<svg viewBox='0 0 {width} {height}' width='{width}' height='{height}' "
        "style='border:1px solid #d1d5db;background:#fff;max-width:100%'>"
        f"<polyline fill='none' stroke='{color}' stroke-width='2' points='{' '.join(pts)}'/></svg>"
    )


def render_html_report(
    report: ComparisonReport,
    *,
    manifest: dict[str, Any] | None = None,
    summaries: dict[str, PortfolioSummary] | None = None,
) -> str:
    """Render standalone offline HTML report with equity, drawdown, monthly, expectancy, costs, exits, incomplete, and ambiguity."""
    import html

    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<title>Prism Backtest Report</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:24px;color:#111827;background:#f9fafb}"
        "table{border-collapse:collapse;width:100%;margin:12px 0;background:#fff}"
        "th,td{border:1px solid #e5e7eb;padding:6px 8px;text-align:right;font-size:13px}"
        "th:first-child,td:first-child{text-align:left}"
        "h1,h2,h3{margin-top:20px}.meta{font-size:12px;color:#4b5563}</style></head><body>",
        "<h1>Prism Backtest Report (Live Disabled)</h1>",
    ]
    if manifest:
        parts.append(
            f"<p class='meta'>run_id={html.escape(str(manifest.get('run_id', '')))} | "
            f"code={html.escape(str(manifest.get('code_fingerprint', ''))[:12])} | "
            f"exit_mode={html.escape(str((manifest.get('fill_assumptions') or {}).get('exit_mode', 'premium')))} | "
            f"fill_priority={html.escape(str((manifest.get('fill_assumptions') or {}).get('fill_priority', 'stop_first')))}</p>"
        )

    parts.append(
        "<table><thead><tr><th>Strategy</th><th>Status</th><th>Trades</th><th>Gross</th>"
        "<th>Costs</th><th>Slippage</th><th>Net</th><th>Net Expectancy</th>"
        "<th>Max Drawdown</th><th>Incomplete Trades</th><th>Ambiguity Count</th></tr></thead><tbody>"
    )
    for name in sorted(report.strategies):
        rep = report.strategies[name]
        p = rep.performance
        r = rep.risk
        dq = rep.data_quality
        exp = p.get("net_expectancy")
        exp_txt = "n/a" if exp is None else f"{float(exp):.2f}"
        parts.append(
            f"<tr><td>{html.escape(name)}</td><td>{html.escape(rep.decision_status)}</td>"
            f"<td>{int(p.get('trade_count', 0))}</td>"
            f"<td>{float(p.get('gross_pnl', 0.0)):.2f}</td>"
            f"<td>{float(p.get('total_charges', 0.0)):.2f}</td>"
            f"<td>{float(p.get('slippage_embedded', 0.0)):.2f}</td>"
            f"<td>{float(p.get('net_pnl', 0.0)):.2f}</td>"
            f"<td>{exp_txt}</td>"
            f"<td>{float(r.get('max_drawdown_rupees', 0.0)):.2f}</td>"
            f"<td>{int(dq.get('unresolved_positions', 0))}</td>"
            f"<td>{int(dq.get('ambiguity_count', 0))}</td></tr>"
        )
    parts.append("</tbody></table>")

    for name in sorted(report.strategies):
        rep = report.strategies[name]
        parts.append(f"<h2>{html.escape(name)}</h2>")
        summ = (summaries or {}).get(name)
        if summ and summ.equity_curve:
            eq_vals = [float(v) for _, v in summ.equity_curve]
            peak = float(summ.opening_wealth)
            dd_vals = []
            for v in eq_vals:
                peak = max(peak, v)
                dd_vals.append(peak - v)
            parts.append(f"<h3>Equity Curve</h3>{_svg_polyline(eq_vals, color='#2563eb')}")
            parts.append(f"<h3>Drawdown Curve</h3>{_svg_polyline(dd_vals, color='#dc2626')}")

        monthly = rep.risk.get("monthly_returns") or {}
        parts.append("<h3>Monthly Returns</h3><table><thead><tr><th>Month</th><th>Net PnL</th></tr></thead><tbody>")
        for mkey in sorted(monthly):
            parts.append(f"<tr><td>{html.escape(str(mkey))}</td><td>{float(monthly[mkey]):.2f}</td></tr>")
        parts.append("</tbody></table>")

        exit_counts: dict[str, int] = {}
        for tr in rep.trades:
            reason = str(tr.get("exit_reason", "unknown"))
            exit_counts[reason] = exit_counts.get(reason, 0) + 1
        parts.append("<h3>Exit Reasons</h3><table><thead><tr><th>Reason</th><th>Count</th></tr></thead><tbody>")
        for reason in sorted(exit_counts):
            parts.append(f"<tr><td>{html.escape(reason)}</td><td>{exit_counts[reason]}</td></tr>")
        parts.append("</tbody></table>")

    parts.append("</body></html>")
    return "\n".join(parts)


def format_comparison_table(payload: dict[str, Any]) -> str:
    """Format a concise plain-text comparison table from a comparison.json dict."""
    strategies = payload.get("strategies") or {}
    lines = [
        f"{'Strategy':<20} {'Status':<13} {'Trades':>6} {'Gross':>10} {'Charges':>9} {'Net':>10} {'MaxDD':>9} {'Reasons'}",
        "-" * 105,
    ]
    for name in sorted(strategies):
        rep = strategies[name]
        perf = rep.get("performance") or {}
        risk = rep.get("risk") or {}
        reasons = ",".join(rep.get("decision_reasons") or [])
        lines.append(
            f"{name:<20} {str(rep.get('decision_status', '?')):<13} "
            f"{int(perf.get('trade_count', 0)):>6} "
            f"{float(perf.get('gross_pnl', 0.0)):>10.2f} "
            f"{float(perf.get('total_charges', 0.0)):>9.2f} "
            f"{float(perf.get('net_pnl', 0.0)):>10.2f} "
            f"{float(risk.get('max_drawdown_rupees', 0.0)):>9.2f} "
            f"{reasons}"
        )
    ranking = payload.get("ranking")
    if ranking:
        top = ", ".join(f"#{r['rank']} {r['strategy']}" for r in ranking)
        lines.append(f"Ranking: {top}")
    else:
        lines.append(f"Ranking: REFUSED ({payload.get('ranking_refused_reason')})")
    lines.append(f"live_enabled={payload.get('live_enabled', False)}")
    return "\n".join(lines)
