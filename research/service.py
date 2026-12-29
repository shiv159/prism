"""Run the existing Prism commands with frozen, locally owned inputs."""
import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

import yaml

from research.data import database, key, publish, snapshot
from research.parameters import declaration, freeze

PROJECT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def catalog():
    cfg = yaml.safe_load((PROJECT / "config/strategies.yaml").read_text(encoding="utf-8"))
    from prism.plugins import discover

    plugins, _ = discover(PROJECT / "strategies")
    return ([{"id": row["id"], "kind": "yaml", "parameters": row["parameters"]}
             for row in cfg["strategies"]] +
            [{"id": identifier, "kind": "python", "parameters": declaration(source)[1]}
             for identifier, (_, source, _) in sorted(plugins.items())])


def cli(directory, args, log, timeout=7200, *, special=None):
    env = {**os.environ, "PRISM_DATA_DIR": str(directory), "PYTHONUTF8": "1",
           "PYTHONPATH": str(PROJECT / "src"), "PRISM_RESEARCH_EXCLUDE_SPECIAL": "1",
           "PRISM_RESEARCH_SPECIAL_SESSIONS": json.dumps(special or {})}
    with log.open("ab") as stream:
        process = subprocess.run([sys.executable, "-m", "prism.app", *map(str, args)],
                                 cwd=PROJECT, env=env, stdout=stream,
                                 stderr=subprocess.STDOUT, timeout=timeout)
    return process.returncode


def run_backtest(root, folder, spec, *, slippage=None, capital=None, checkpoint=None,
                 entry_delay=0, brokerage_factor=1, frozen=None):
    registry = root / "trial-registry"
    registry.mkdir(exist_ok=True)
    receipt = registry / (key(str(folder.resolve())) + ".json")
    record = {"path": str(folder.resolve()), "request": spec, "capital": capital,
              "slippage": slippage, "entry_delay": entry_delay,
              "brokerage_factor": brokerage_factor, "status": "running"}
    publish(receipt, record)
    try:
        result = _run_backtest(root, folder, spec, slippage, capital, checkpoint,
                               entry_delay, brokerage_factor, frozen)
    except Exception as error:
        publish(receipt, record | {"status": "failed", "error": str(error)})
        raise
    publish(receipt, record | {"status": result["status"]})
    return result


def _run_backtest(root, folder, spec, slippage, capital, checkpoint, entry_delay,
                  brokerage_factor, frozen):
    from research.validation import capture

    folder.mkdir(parents=True, exist_ok=True)
    output = folder / "output"
    if (folder / "finished.json").is_file():
        return read(folder / "finished.json")
    db = folder / "market.duckdb"
    expiry, terms = database(root, spec["dataset"], spec["start"], spec["end"], db)
    config_path = frozen / "strategy.yaml" if frozen else PROJECT / "config/strategies.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    identifier = spec["strategy"]
    selected = next((item for item in config["strategies"] if item["id"] == identifier), None)
    plugin_dir = folder / "plugins"
    command = ["--strategies", identifier] if selected else ["--strategy", identifier, "--plugins", plugin_dir]
    if selected and spec.get("selector"):
        raise ValueError("Dynamic selectors currently require a Python strategy")
    if selected:
        values = spec.get("parameters", {})
        if values.keys() - selected["parameters"].keys():
            raise ValueError("Unsupported strategy parameters")
        selected["parameters"].update(values)
        config["strategies"] = [selected]
    else:
        plugin_dir.mkdir(exist_ok=True)
        if frozen:
            from shutil import copyfile

            scripts = list((frozen / "plugins").glob("*.py"))
            if len(scripts) != 1:
                raise ValueError("Frozen plugin source is unavailable")
            copyfile(scripts[0], plugin_dir / scripts[0].name)
        else:
            from prism.plugins import discover

            plugins, _ = discover(PROJECT / "strategies")
            if identifier not in plugins:
                raise ValueError("Unknown strategy")
            original, source, _ = plugins[identifier]
            (plugin_dir / original.name).write_text(freeze(source, spec.get("parameters", {})),
                                                   encoding="utf-8")
    if slippage is not None:
        config["execution"]["slippage_ticks"] = slippage
    if entry_delay:
        config["execution"]["research_entry_delay"] = entry_delay
    if brokerage_factor != 1:
        config["execution"]["brokerage_per_order"] *= brokerage_factor
    if capital is not None:
        config["account"]["capital"] = capital
    cfg = folder / "strategy.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    prep = folder / "prepared"
    log = folder / "run.log"
    publish(folder / "request.json", spec)
    if checkpoint is not None:
        checkpoint("Preparing snapshot and coverage")
    rc = cli(root, ["data", "prepare", "--database", db, "--start", spec["start"],
                    "--end", spec["end"], "--config", cfg, "--expiry-registry", expiry,
                    "--contract-terms", terms, "--out", prep, *([] if selected else ["--plugin-evidence"])],
             log, special=spec.get("special_sessions"))
    report = prep / "coverage.json"
    if not report.is_file():
        raise ValueError(log.read_text(encoding="utf-8", errors="replace")[-2500:])
    coverage = read(report)
    candidate_windows = {"status": "not_evaluated", "ready": None, "total": None}
    if selected:
        ready, total = coverage["ready_for_backtest"], coverage["total_candidates"]
        window_status = "no_candidates" if not total else "ready" if ready == total else "incomplete"
        candidate_windows = {"status": window_status, "ready": ready, "total": total}
    readiness = {
        "imported": {"dataset": spec["dataset"], "matching_months": snapshot(root, spec["dataset"])["months"]},
        "candidate_windows": candidate_windows,
        "missing_slots": coverage.get("missing_slots"),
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


def metrics(folder, result, stressed, spec, capital):
    gains = losses = equity = peak = drawdown = 0.0
    months = {day[:7]: 0.0 for day in result["coverage"]["expected_sessions"]}
    trades = trade_rows(folder)
    for row in sorted(trades, key=lambda trade: int(trade["exit_ts"])):
        pnl = float(row["net_pnl"])
        month = datetime.fromtimestamp(int(row["exit_ts"]), timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m")
        months[month] = months.get(month, 0) + pnl
        gains += max(0, pnl)
        losses += max(0, -pnl)
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / (capital + peak) * 100)
    return {"id": folder.name, "parameters": spec.get("parameters", {}),
            "net_pnl": round(equity, 2), "drawdown": drawdown,
            "profit_factor": gains / losses if losses else None,
            "consistency": sum(v > 0 for v in months.values()) / len(months) if months else 0,
            "trades": len(trades), "stressed_pnl": stressed,
            "verified": result["status"] == "complete"}


def export_run(root, folder, target):
    if read(folder / "finished.json")["status"] != "complete":
        raise ValueError("Run has incomplete evidence")
    spec = read(folder / "request.json")
    if spec.get("selector") or spec.get("special_sessions"):
        raise ValueError("Custom selectors and session cutoffs are research only")
    args = ["export", "--run", folder / "output", "--strategy", spec["strategy"],
            "--out", target, "--purpose", "analyzer"]
    if (folder / "plugins").is_dir():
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


def comparable_trades(folder):
    """Preserve trade economics and timing when refreshing older release evidence."""
    numbers = ("entry_ts", "exit_ts", "strike", "qty", "entry_price", "exit_price", "net_pnl")
    return sorted(
        (str(row.get("opt_type") or row.get("side")).upper(), str(row.get("expiry") or ""),
         *(Decimal(str(row[key])) for key in numbers))
        for row in trade_rows(folder)
    )


def export_with_replay(root, folder, target, replay_folder, progress):
    try:
        return export_run(root, folder, target)
    except ValueError as error:
        if "Source drift detected" not in str(error):
            raise
    progress("Replaying the saved snapshot and frozen strategy for current export evidence")
    spec = read(folder / "request.json")
    result = run_backtest(root, replay_folder, spec, frozen=folder)
    if result["status"] != "complete" or comparable_trades(folder) != comparable_trades(replay_folder):
        raise ValueError("The refreshed replay differs from the saved trades. Review a new backtest before exporting.")
    return export_run(root, replay_folder, target)
