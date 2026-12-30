"""Run the existing Prism commands with frozen, locally owned inputs."""
import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from research.data import database, key, publish, snapshot
from research.parameters import declaration, freeze

PROJECT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def catalog():
    from prism.plugins import discover

    plugins, _ = discover(PROJECT / "strategies")
    return [{"id": identifier, "kind": "python", "parameters": declaration(source)[1]}
            for identifier, (_, source, _) in sorted(plugins.items())]


def cli(directory, args, log, timeout=7200, *, special=None):
    env = {**os.environ, "PRISM_DATA_DIR": str(directory), "PYTHONUTF8": "1",
           "PYTHONPATH": str(PROJECT / "src"), "PRISM_RESEARCH_EXCLUDE_SPECIAL": "1",
           "PRISM_RESEARCH_SPECIAL_SESSIONS": json.dumps(special or {})}
    with log.open("ab") as stream:
        process = subprocess.run([sys.executable, "-m", "prism.app", *map(str, args)],
                                 cwd=PROJECT, env=env, stdout=stream,
                                 stderr=subprocess.STDOUT, timeout=timeout)
    return process.returncode


def _write_atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        tmp.write(content)
        temp_path = Path(tmp.name)
    temp_path.replace(path)


def execution_config(folder):
    path = folder / "execution.yaml"
    legacy_snapshot = not path.is_file() and (folder / "plugins").is_dir()
    if legacy_snapshot:
        # Older Python runs stored execution defaults alongside the old catalog.
        path = folder / "strategy.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    if legacy_snapshot:
        config.pop("strategies", None)
    elif "strategies" in config:
        raise ValueError("Define strategies in Python files only")
    return config


def _read_strategy_source(identifier, source_dir=None):
    if source_dir:
        scripts = list((source_dir / "plugins").glob("*.py"))
        if len(scripts) != 1:
            raise ValueError("Frozen plugin source is unavailable")
        return execution_config(source_dir), scripts[0].name, scripts[0].read_text(encoding="utf-8")
    from prism.plugins import discover

    plugins, _ = discover(PROJECT / "strategies")
    if identifier not in plugins:
        raise ValueError("Unknown strategy")
    original, source, _ = plugins[identifier]
    return execution_config(PROJECT / "config"), original.name, source


def snapshot_strategy(destination, identifier):
    """Capture the strategy definition and execution defaults once for reproducible runs."""
    return materialize_variant(None, destination, identifier)


def materialize_variant(source_dir, destination, identifier, parameters=None):
    """Freeze a catalog strategy or apply parameters to its saved source."""
    if (destination / "execution.yaml").is_file() or (destination / "strategy.yaml").is_file():
        return destination
    config, plugin_name, source = _read_strategy_source(identifier, source_dir)
    _write_atomic(destination / "plugins" / plugin_name, freeze(source, parameters or {}))
    _write_atomic(destination / "execution.yaml", yaml.safe_dump(config, sort_keys=False))
    return destination


def run_backtest(root, folder, spec, *, slippage=None, capital=None, checkpoint=None,
                 entry_delay=0, brokerage_factor=1, frozen=None, replay_mode=None):
    from prism.core.decisions import validate_replay_mode

    mode = validate_replay_mode(replay_mode if replay_mode is not None else spec.get("replay_mode", "strict"))
    registry = root / "trial-registry"
    registry.mkdir(exist_ok=True)
    receipt = registry / (key(str(folder.resolve())) + ".json")
    record = {"path": str(folder.resolve()), "request": spec, "capital": capital,
              "slippage": slippage, "entry_delay": entry_delay,
              "brokerage_factor": brokerage_factor, "replay_mode": mode, "status": "running"}
    publish(receipt, record)
    try:
        result = _run_backtest(root, folder, spec, slippage, capital, checkpoint,
                               entry_delay, brokerage_factor, frozen, mode)
    except Exception as error:
        publish(receipt, record | {"status": "failed", "error": str(error)})
        raise
    publish(receipt, record | {"status": result["status"]})
    return result


def _run_backtest(root, folder, spec, slippage, capital, checkpoint, entry_delay,
                  brokerage_factor, frozen, replay_mode="strict"):
    from research.validation import capture

    folder.mkdir(parents=True, exist_ok=True)
    output = folder / "output"
    if (folder / "finished.json").is_file():
        return read(folder / "finished.json")
    identifier = spec["strategy"]
    config, plugin_name, source = _read_strategy_source(identifier, frozen)
    if not frozen:
        source = freeze(source, spec.get("parameters", {}))
    db = folder / "market.duckdb"
    expiry, terms = database(root, spec["dataset"], spec["start"], spec["end"], db)
    plugin_dir = folder / "plugins"
    _write_atomic(plugin_dir / plugin_name, source)
    command = ["--strategy", identifier, "--plugins", plugin_dir]
    if slippage is not None:
        config["execution"]["slippage_ticks"] = slippage
    if entry_delay:
        config["execution"]["research_entry_delay"] = entry_delay
    if brokerage_factor != 1:
        config["execution"]["brokerage_per_order"] *= brokerage_factor
    config["execution"]["replay_mode"] = replay_mode
    if capital is not None:
        config["account"]["capital"] = capital
    cfg = folder / "execution.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    prep = folder / "prepared"
    log = folder / "run.log"
    publish(folder / "request.json", spec)
    if checkpoint is not None:
        checkpoint("Preparing snapshot and coverage")
    rc = cli(root, ["data", "prepare", "--database", db, "--start", spec["start"],
                    "--end", spec["end"], "--config", cfg, "--expiry-registry", expiry,
                    "--contract-terms", terms, "--out", prep],
             log, special=spec.get("special_sessions"))
    report = prep / "coverage.json"
    if not report.is_file():
        raise ValueError(log.read_text(encoding="utf-8", errors="replace")[-2500:])
    coverage = read(report)
    readiness = {
        "imported": {"dataset": spec["dataset"], "matching_months": snapshot(root, spec["dataset"])["months"]},
        "raw_option_gaps": coverage.get("raw_option_gaps"),
        "preparation": coverage["status"],
        "replay": "not_run",
    }
    result = {"status": "incomplete", "coverage": coverage, "readiness": readiness}
    if rc:
        capture(folder, result, spec, config["account"]["capital"])
        publish(folder / "finished.json", result)
        return result
    if spec.get("selector"):
        manifest = read(prep / "manifest.json")
        publish(prep / "manifest.json", manifest | {"research_selector": spec["selector"]})
    if checkpoint is not None:
        checkpoint("Replaying the prepared strategy")
    rc = cli(root, ["backtest", "--prepared", prep / "manifest.json", *command, "--out", output], log,
             special=spec.get("special_sessions"))
    comparison = output / "comparison.json"
    complete = rc == 0 and comparison.is_file()
    readiness["replay"] = "complete" if complete else "incomplete"
    if complete:
        result["status"] = "complete"
    else:
        result["error"] = log.read_text(encoding="utf-8", errors="replace")[-2500:]
    if comparison.is_file():
        result["comparison"] = read(comparison)
    capture(folder, result, spec, config["account"]["capital"])
    publish(folder / "finished.json", result)
    return result


def trade_rows(folder):
    output = folder / "output"
    if (output / "trades.csv").is_file():
        with (output / "trades.csv").open(encoding="utf-8", newline="") as file:
            return list(csv.DictReader(file))
    if (output / "result.json").is_file():
        return read(output / "result.json")["trades"]
    return []


def closed_trade_equity(trades):
    total = Decimal(0)
    points = []
    for trade in sorted(trades, key=lambda row: int(row["exit_ts"])):
        total += Decimal(str(trade["net_pnl"]))
        points.append({"ts": int(trade["exit_ts"]), "net_pnl": float(total)})
    return points


def _trade_side(row):
    raw = str(row.get("opt_type") or row.get("side") or "").strip().upper()
    if raw in ("CE", "CALL"):
        return "CE"
    if raw in ("PE", "PUT"):
        return "PE"
    return raw


def _bucket_stats(rows):
    from statistics import median

    ordered = sorted(rows, key=lambda row: int(row["exit_ts"]))
    nets = [float(row["net_pnl"]) for row in ordered]
    grosses = [float(row.get("gross_pnl", row["net_pnl"])) for row in ordered]
    costs = [float(row.get("cost") if row.get("cost") not in (None, "") else row.get("costs") or 0) for row in ordered]
    holds = [max(0.0, (int(row["exit_ts"]) - int(row["entry_ts"])) / 60.0) for row in ordered]
    wins = [v for v in nets if v > 0]
    losses = [v for v in nets if v < 0]
    gain_sum = sum(wins)
    loss_sum = sum(-v for v in losses)
    max_win_streak = max_loss_streak = cur_win = cur_loss = 0
    for v in nets:
        if v > 0:
            cur_win += 1
            cur_loss = 0
            max_win_streak = max(max_win_streak, cur_win)
        elif v < 0:
            cur_loss += 1
            cur_win = 0
            max_loss_streak = max(max_loss_streak, cur_loss)
        else:
            cur_win = cur_loss = 0
    total = len(ordered)
    avg_win = round(sum(wins) / len(wins), 2) if wins else None
    avg_loss = round(sum(losses) / len(losses), 2) if losses else None
    return {
        "trades": total,
        "wins": len(wins),
        "losses": len(losses),
        "net_pnl": round(sum(nets), 2),
        "gross_pnl": round(sum(grosses), 2),
        "total_cost": round(sum(costs), 2),
        "win_rate": round(100.0 * len(wins) / total, 2) if total else None,
        "profit_factor": round(gain_sum / loss_sum, 4) if loss_sum > 0 else None,
        "expectancy": round(sum(nets) / total, 2) if total else None,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "median_win": round(median(wins), 2) if wins else None,
        "median_loss": round(median(losses), 2) if losses else None,
        "win_loss_ratio": round(abs(avg_win / avg_loss), 2) if avg_win is not None and avg_loss not in (None, 0) else None,
        "max_win_streak": max_win_streak,
        "max_loss_streak": max_loss_streak,
        "avg_hold_minutes": round(sum(holds) / total, 1) if total else None,
        "median_hold_minutes": round(median(holds), 1) if total else None,
    }


def closed_trade_drawdown(points, capital=None, *, initial_peak_ts=None):
    """Compute independent peak-to-trough rupee and percentage closed-trade drawdowns.

    `points` yields chronological `(net_pnl, ts)` pairs. Percentage drawdown is tracked
    separately against `capital + peak` whenever `capital` is finite and positive.
    """
    has_capital = (
        not isinstance(capital, bool)
        and isinstance(capital, (int, float))
        and isfinite(capital)
        and capital > 0
    )
    equity = peak = 0.0
    peak_ts = initial_peak_ts
    max_dd_rupees = 0.0
    max_dd_pct = 0.0 if has_capital else None
    dd_peak_ts = dd_trough_ts = None
    dd_trough_pnl = 0.0
    pct_peak_ts = pct_trough_ts = None
    for net, ts in points:
        equity += net
        if equity >= peak:
            peak = equity
            peak_ts = ts
        dd_rupees = peak - equity
        if dd_rupees > max_dd_rupees:
            max_dd_rupees = dd_rupees
            dd_peak_ts = peak_ts
            dd_trough_ts = ts
            dd_trough_pnl = equity
        if has_capital:
            dd_pct = 100.0 * dd_rupees / (capital + peak)
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct
                pct_peak_ts = peak_ts
                pct_trough_ts = ts
    return {
        "pct": max_dd_pct,
        "rupees": max_dd_rupees,
        "peak_ts": dd_peak_ts,
        "trough_ts": dd_trough_ts,
        "trough_pnl": dd_trough_pnl,
        "pct_peak_ts": pct_peak_ts,
        "pct_trough_ts": pct_trough_ts,
    }


def run_analytics(trades, capital=None, expected_sessions=None):
    """Aggregate exact full-run stats, daily P&L, CE/PE splits, time-of-day, and max DD."""
    ist = timezone(timedelta(hours=5, minutes=30))
    ordered = sorted(trades, key=lambda row: int(row["exit_ts"]))
    ce_rows = [row for row in ordered if _trade_side(row) == "CE"]
    pe_rows = [row for row in ordered if _trade_side(row) == "PE"]
    all_stats = _bucket_stats(ordered)

    daily_map = {}
    time_of_day = []
    dd_points = []
    for row in ordered:
        exit_ts = int(row["exit_ts"])
        entry_ts = int(row["entry_ts"])
        net = float(row["net_pnl"])
        side = _trade_side(row)
        raw_day = str(row.get("session_date") or "").strip()
        day = raw_day if len(raw_day) == 10 and raw_day[4] == "-" and raw_day[7] == "-" else datetime.fromtimestamp(exit_ts, ist).strftime("%Y-%m-%d")
        bucket = daily_map.setdefault(day, {"date": day, "net_pnl": 0.0, "trades": 0, "wins": 0, "losses": 0})
        bucket["net_pnl"] = round(bucket["net_pnl"] + net, 2)
        bucket["trades"] += 1
        if net > 0:
            bucket["wins"] += 1
        elif net < 0:
            bucket["losses"] += 1

        entry_dt = datetime.fromtimestamp(entry_ts, ist)
        time_of_day.append({
            "entry_minute": entry_dt.hour * 60 + entry_dt.minute,
            "entry_label": entry_dt.strftime("%H:%M"),
            "date": day,
            "opt_type": side,
            "net_pnl": round(net, 2),
            "held_minutes": round(max(0.0, (exit_ts - entry_ts) / 60.0), 1),
            "exit_reason": str(row.get("exit_reason") or row.get("reason") or ""),
        })
        dd_points.append((net, exit_ts))

    initial_peak_ts = int(ordered[0]["entry_ts"]) if ordered else None
    dd = closed_trade_drawdown(dd_points, capital=capital, initial_peak_ts=initial_peak_ts)
    expected = sorted(set(expected_sessions or []))
    all_sessions = sorted(set(daily_map) | set(expected))
    daily = [daily_map[d] for d in sorted(daily_map)]
    winning_days = sum(1 for d in all_sessions if d in daily_map and daily_map[d]["net_pnl"] > 0)
    losing_days = sum(1 for d in all_sessions if d in daily_map and daily_map[d]["net_pnl"] < 0)
    flat_days = len(all_sessions) - winning_days - losing_days
    time_of_day.sort(key=lambda item: (item["entry_minute"], item["date"]))

    return {
        **all_stats,
        "day_win_rate": round(100.0 * winning_days / len(all_sessions), 2) if all_sessions else None,
        "winning_days": winning_days,
        "losing_days": losing_days,
        "flat_days": flat_days,
        "daily": daily,
        "expected_sessions": expected,
        "breakdown": {
            "all": all_stats,
            "ce": _bucket_stats(ce_rows),
            "pe": _bucket_stats(pe_rows),
        },
        "time_of_day": time_of_day,
        "max_closed_drawdown": {
            "pct": round(dd["pct"], 4) if dd["pct"] is not None else None,
            "rupees": round(dd["rupees"], 2),
            "peak_ts": dd["peak_ts"],
            "trough_ts": dd["trough_ts"],
            "trough_pnl": round(dd["trough_pnl"], 2),
            "pct_peak_ts": dd["pct_peak_ts"],
            "pct_trough_ts": dd["pct_trough_ts"],
        },
    }


def metrics(folder, result, stressed, spec, capital):
    gains = losses = equity = 0.0
    months = {day[:7]: 0.0 for day in result["coverage"]["expected_sessions"]}
    trades = sorted(trade_rows(folder), key=lambda trade: int(trade["exit_ts"]))
    dd_points = []
    for row in trades:
        pnl = float(row["net_pnl"])
        exit_ts = int(row["exit_ts"])
        month = datetime.fromtimestamp(exit_ts, timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m")
        months[month] = months.get(month, 0) + pnl
        gains += max(0, pnl)
        losses += max(0, -pnl)
        equity += pnl
        dd_points.append((pnl, exit_ts))
    dd = closed_trade_drawdown(dd_points, capital=capital)["pct"]
    if dd is None:
        raise ValueError("Capital must be finite and positive")
    comparison = result.get("comparison") or {}
    exec_summary = comparison.get("execution_summary") or {}
    return {"id": folder.name, "parameters": spec.get("parameters", {}),
            "net_pnl": round(equity, 2), "drawdown": dd,
            "profit_factor": gains / losses if losses else None,
            "consistency": sum(v > 0 for v in months.values()) / len(months) if months else 0,
            "trades": len(trades), "stressed_pnl": stressed,
            "verified": result["status"] == "complete",
            "replay_mode": comparison.get("replay_mode") or spec.get("replay_mode") or "strict",
            "rejected_entries": exec_summary.get("rejected_entries", 0),
            "entry_acceptance_pct": exec_summary.get("entry_acceptance_pct")}


def export_run(root, folder, target):
    if read(folder / "finished.json")["status"] != "complete":
        raise ValueError("Run has incomplete evidence")
    spec = read(folder / "request.json")
    if spec.get("selector") or spec.get("special_sessions"):
        raise ValueError("Custom selectors and session cutoffs are research only")
    args = ["export", "--run", folder / "output", "--strategy", spec["strategy"],
            "--out", target, "--purpose", "analyzer"]
    if len(list((folder / "plugins").glob("*.py"))) != 1:
        raise ValueError("Frozen Python strategy is unavailable")
    args.extend(["--plugins", folder / "plugins"])
    log = folder / "export.log"
    offset = log.stat().st_size if log.exists() else 0
    if cli(root, args, log):
        with log.open("rb") as stream:
            stream.seek(offset)
            output = stream.read().decode("utf-8", errors="replace")
        raise ValueError(output[-2500:])
    receipt = read(target / "release.json")
    if receipt.get("orders_enabled") is not False or receipt.get("live_enabled") is not False:
        raise ValueError("Research export requires an order-disabled Analyzer release")
    scripts = list(target.glob("*.py"))
    if len(scripts) != 1:
        raise ValueError("Expected exactly one exported strategy")
    return receipt | {"script": scripts[0].name}
