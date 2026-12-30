"""Build compact validation reports from saved run evidence."""
from datetime import date
from math import isfinite
from pathlib import Path

import duckdb
from research.data import key

from research.experiments import end_month, holdout_outcome, shift
from research.optimize import DEFAULT_WEIGHTS, rank
from research.parameters import declaration
from research.service import execution_config, metrics, read, run_backtest
from research.validation import (
    DEFAULT_SIMULATION, analyze, capture, trade_metrics, trade_shuffle_monte_carlo,
)


def trial(folder):
    from prism.core.decisions import validate_replay_mode

    record = read(folder / "trial.json")
    record["id"] = folder.name
    record["path"] = str(folder)
    config = execution_config(folder)
    record["execution"] = config["execution"]
    record["replay_mode"] = validate_replay_mode(config["execution"].get("replay_mode", "strict"))
    record["engine"] = "python"
    comparison_path = folder / "output" / "comparison.json"
    if comparison_path.is_file():
        comparison = read(comparison_path)
        record["execution_summary"] = comparison.get("execution_summary")
        record["rejected_entries"] = comparison.get("rejected_entries", [])
    scripts = list((folder / "plugins").glob("*.py"))
    record["parameters"] = (declaration(scripts[0].read_text(encoding="utf-8"))[1]
                            if len(scripts) == 1 else record["request"].get("parameters", {}))
    stress = folder.with_name(folder.name + "-stress") / "trial.json"
    if stress.exists():
        candidate = read(stress)
        if candidate["status"] == "complete" and candidate["sessions"] == record["sessions"]:
            record["stress"] = candidate["trades"]
    return record


def benchmark_history(root, folder):
    history = {}
    if (folder / "market.duckdb").exists():
        with duckdb.connect(str(folder / "market.duckdb"), read_only=True) as db:
            closes = db.execute("""
                SELECT CAST(timezone('Asia/Kolkata', to_timestamp(ts)) AS DATE) AS day,
                       arg_max(close, ts)
                FROM index_1m WHERE underlying = 'NIFTY' GROUP BY day ORDER BY day
            """).fetchall()
        history["nifty"] = {
            day.isoformat(): close / previous - 1
            for (_, previous), (day, close) in zip(closes, closes[1:])
            if (isinstance(previous, (int, float)) and isinstance(close, (int, float))
                and not isinstance(previous, bool) and not isinstance(close, bool)
                and isfinite(previous) and isfinite(close) and previous > 0 and close > 0)
        }
    path = root / "evidence" / "risk-free-daily.json"
    if path.exists():
        try:
            rates = read(path)
        except (OSError, ValueError):
            rates = None
        if isinstance(rates, dict):
            history["risk_free"] = {
                day: float(value) for day, value in rates.items()
                if (isinstance(day, str) and type(value) in (int, float)
                    and isfinite(value) and -1 < value < 1)
            }
    return history


def saved_trial(folder, result, spec):
    path = folder / "trial.json"
    if not path.exists():
        config = execution_config(folder)
        capital = config["account"]["capital"]
        capture(folder, result, spec, capital)
    return trial(folder)


def archived_trials(root, anchor, exclude_paths=None):
    """Find prior baseline trials in the same family and evidence window."""
    fields = ("strategy", "dataset", "start", "end", "selector", "special_sessions")
    expected = tuple(anchor["request"].get(field) or None for field in fields)
    runs_root = (root / "runs").resolve()
    excluded = {Path(anchor["path"]).resolve()}
    if exclude_paths:
        excluded.update(Path(p).resolve() for p in exclude_paths)
    counts = {}
    candidates = []
    registry = root / "trial-registry"
    if not registry.is_dir():
        return candidates, counts
    for receipt in sorted(registry.glob("*.json")):
        try:
            record = read(receipt)
            path = Path(record["path"]).resolve()
            if (path in excluded or path.name.endswith("-stress")
                    or path.name.startswith("scenario-") or record["slippage"] is not None
                    or record["entry_delay"] or record["brokerage_factor"] != 1
                    or not path.is_relative_to(runs_root)):
                continue
            spec = record["request"]
            if tuple(spec.get(field) or None for field in fields) != expected:
                continue
            status = record["status"]
        except (OSError, ValueError, KeyError, TypeError):
            counts["unreadable"] = counts.get("unreadable", 0) + 1
            continue
        counts[status] = counts.get(status, 0) + 1
        if status == "complete" and path.exists() and (path / "trial.json").exists():
            try:
                previous = trial(path)
            except (OSError, ValueError, KeyError, TypeError):
                counts["unreadable"] = counts.get("unreadable", 0) + 1
                continue
            if (previous["capital"] == anchor["capital"]
                    and previous["execution"] == anchor["execution"]
                    and previous.get("replay_mode", "strict") == anchor.get("replay_mode", "strict")):
                candidates.append(previous)
    return candidates, counts


def build_report(root, target, source_job, profile, progress):
    spec = source_job["request"]
    saved = source_job["result"]
    source = root / "runs" / source_job["id"]
    experiment = source_job["operation"] == "experiment"
    run = spec["run"] if experiment else spec
    ranking_settings = spec if experiment else {
        "weights": DEFAULT_WEIGHTS, "minimum_trades": 30, "maximum_drawdown": 25,
    }
    windows = []
    dev_rows = []
    if not experiment:
        rows = [saved_trial(source, saved, run)]
        windows.append(("Backtest", rows, source.name, source))
    else:
        def _folder_order(item):
            if item.name == "training":
                return (0, 0)
            if item.name.startswith("fold-"):
                return (1, int(item.name.rsplit("-", 1)[1]))
            return (2, 0)

        exp_folders = [
            f for f in source.iterdir()
            if f.is_dir() and (f.name in ("training", "final-training") or f.name.startswith("fold-"))
        ]
        for folder in sorted(exp_folders, key=_folder_order):
            if folder.name == "training":
                selection = saved
            elif folder.name == "final-training":
                selection = saved.get("final_selection", {})
            else:
                n = int(folder.name.rsplit("-", 1)[1])
                folds = saved.get("folds", [])
                selection = folds[n].get("selection", {}) if n < len(folds) else {}
            candidates = [path for path in sorted(folder.glob("variant-*"))
                          if not path.name.endswith("-stress") and (path / "finished.json").exists()]
            if not candidates:
                continue
            rows = [saved_trial(path, read(path / "finished.json"), read(path / "request.json"))
                    for path in candidates]
            if folder.name in ("final-training", "training") or not dev_rows:
                dev_rows = rows
            winner = next(iter(selection.get("ranked", [])), {})
            windows.append((folder.name, rows, winner.get("id"), candidates[0]))
        if spec["walk_forward"] and dev_rows:
            rows = dev_rows
            development_end = str(end_month(shift(date.fromisoformat(run["start"]), 47)))
            scores, development_rows = [], []
            for i, row in enumerate(rows):
                progress(f"Four-year replay {i + 1}/{len(rows)}")
                request = run | {"end": development_end,
                                 "parameters": row["request"].get("parameters", {})}
                path = target / "development" / f"variant-{i:03}"
                frozen = Path(row["path"])
                result = run_backtest(root, path, request, capital=row["capital"], frozen=frozen)
                stress = None
                if result["status"] == "complete" and spec["weights"].get("stressed_pnl"):
                    adverse = path.with_name(path.name + "-stress")
                    stressed = run_backtest(root, adverse, request, capital=row["capital"],
                                            slippage=4, frozen=frozen)
                    if stressed["status"] == "complete":
                        stress = metrics(adverse, stressed, None, request, row["capital"])["net_pnl"]
                development_rows.append(saved_trial(path, result, request))
                scores.append(metrics(path, result, stress, request, row["capital"]))
            ranking = rank(scores, spec["weights"], spec["minimum_trades"], spec["maximum_drawdown"])
            winner = next(iter(ranking["ranked"]), {}).get("id")
            windows.insert(0, ("Four-year development", development_rows, winner,
                               target / "development" / "variant-000"))
    reports = []
    for label, candidates, chosen, folder in windows:
        progress(f"Analyzing {label}")
        exclude_paths = {row["path"] for row in candidates}
        prior, attempts = archived_trials(root, candidates[0], exclude_paths=exclude_paths)
        winner = next((row for row in candidates if row["id"] == chosen
                       and row["daily_returns"] is not None), None)
        distinct = {}
        for row in ([winner] if winner else []) + candidates + prior:
            parameters = tuple(sorted(row["parameters"].items()))
            distinct.setdefault(parameters, row | {"id": row["path"]})
        records = list(distinct.values())
        window_settings = ranking_settings
        if not experiment and not any(row.get("stress") is not None for row in records):
            weights = {k: v for k, v in ranking_settings["weights"].items() if k != "stressed_pnl"}
            if weights:
                window_settings = ranking_settings | {"weights": weights}
        benchmark = benchmark_history(root, folder)
        details = analyze(records, window_settings, winner["path"] if winner else None,
                          benchmark, progress, profile.get("simulation"))
        details["archived_attempts"] = attempts
        if winner:
            details["basis"] = key({
                "capital": winner["capital"], "execution": winner["execution"], "engine": winner["engine"],
                "replay_mode": winner.get("replay_mode", "strict"),
                "special_sessions": winner["request"].get("special_sessions") or {},
            })
            details["replay_mode"] = winner.get("replay_mode", "strict")
            details["execution_summary"] = winner.get("execution_summary")
            details["rejected_entries"] = winner.get("rejected_entries", [])
            details["monthly_returns"] = monthly_returns(winner)
            details["regimes"] = regimes(winner, benchmark.get("nifty", {}))
            days = set(winner["sessions"])
            details["performance"] = trade_metrics(winner, days)
            details["parameters"] = winner["parameters"]
            details["parameter_grid"] = [
                {
                    "parameters": row["parameters"],
                    "pnl": sum(pnl for _, pnl in row["trades"]),
                    "drawdown": tm["drawdown"],
                    "profit_factor": tm["profit_factor"],
                }
                for row in records if row["daily_returns"] is not None
                for tm in (trade_metrics(row, days),)
            ]
            neighbors = adjacent_variants(details["parameters"], details["parameter_grid"])
            details["stability"] = (sum(row["pnl"] > 0 for row in neighbors) / len(neighbors)
                                    if neighbors else None)
            details["sensitivity"] = sensitivity_profile(
                details["performance"]["profit_factor"], neighbors
            )
            sim = DEFAULT_SIMULATION | (profile.get("simulation") or {})
            details["trade_shuffle"] = trade_shuffle_monte_carlo(
                [pnl for day, pnl in winner["trades"] if day in days],
                winner["capital"], sim["monte_carlo"], sim["seed"],
            )
            details["concentration"] = sum(sorted(winner["daily_returns"], reverse=True)[:5])
            if label in ("Backtest", "training", "Four-year development"):
                details["stress"] = stress_tests(root, target / "stress", winner, progress)
                details["stress_baseline_delta"] = (
                    round(details["stress"][0]["pnl"] - details["performance"]["net_pnl"], 2)
                    if details["stress"][0]["pnl"] is not None else None
                )
        reports.append({"label": label, **details})
    holdout_job = None
    receipt_path = source / "holdout-job.json"
    if receipt_path.exists():
        try:
            holdout_job_id = read(receipt_path)["id"]
            holdout_job_file = root / "jobs" / holdout_job_id / "job.json"
            if holdout_job_file.exists():
                holdout_job = read(holdout_job_file)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    holdout_state, holdout_payload = holdout_outcome(holdout_job, saved.get("holdout"))
    return {"strategy": run["strategy"], "dataset": run["dataset"], "source": source_job["id"],
            "replay_mode": run.get("replay_mode", "strict"),
            "profile": profile, "windows": reports,
            "holdout": holdout_payload if holdout_payload is not None else holdout_state,
            "holdout_status": holdout_state,
            "folds": [{k: v for k, v in fold.items() if k != "selection"}
                      for fold in saved.get("folds", [])]}


def sensitivity_profile(selected_pf, neighbors):
    """Classify immediate parameter neighborhood as Plateau, Spike, or Unprofitable."""
    sel_pf = float(selected_pf) if (isinstance(selected_pf, (int, float))
                                    and not isinstance(selected_pf, bool)
                                    and isfinite(selected_pf)) else None
    if not neighbors:
        return {"classification": "Insufficient", "selected_pf": sel_pf,
                "neighbor_count": 0, "profitable_neighbors": 0,
                "mean_neighbor_pf": None, "min_neighbor_pf": None,
                "pf_retention": None, "reason": "No adjacent grid neighbors"}
    profitable = sum(row["pnl"] > 0 for row in neighbors)
    pfs = [float(row["profit_factor"]) for row in neighbors
           if (isinstance(row.get("profit_factor"), (int, float))
               and not isinstance(row.get("profit_factor"), bool)
               and isfinite(row["profit_factor"]))]
    mean_pf = sum(pfs) / len(pfs) if pfs else None
    min_pf = min(pfs) if pfs else None
    retention = (mean_pf / sel_pf) if (sel_pf is not None and sel_pf > 0 and mean_pf is not None) else None
    if sel_pf is None or sel_pf <= 1.0:
        classification = "Unprofitable"
        reason = "Selected variant profit factor is at or below 1.0"
    elif (retention is not None and retention >= 0.80
          and profitable / len(neighbors) >= 0.75
          and min_pf is not None and min_pf > 1.0):
        classification = "Plateau"
        reason = "Neighbors remain profitable with ≥80% mean PF retention"
    else:
        classification = "Spike"
        reason = "Performance drops sharply or turns unprofitable at adjacent parameters"
    return {
        "classification": classification,
        "selected_pf": sel_pf,
        "neighbor_count": len(neighbors),
        "profitable_neighbors": profitable,
        "mean_neighbor_pf": mean_pf,
        "min_neighbor_pf": min_pf,
        "pf_retention": retention,
        "reason": reason,
    }


def adjacent_variants(selected, rows):
    neighbors = []
    for key, value in selected.items():
        same_axis = [row for row in rows if row["parameters"].keys() == selected.keys()
                     and all(v == row["parameters"][k] for k, v in selected.items() if k != key)]
        below = [row for row in same_axis if row["parameters"][key] < value]
        above = [row for row in same_axis if row["parameters"][key] > value]
        if below:
            neighbors.append(max(below, key=lambda row: row["parameters"][key]))
        if above:
            neighbors.append(min(above, key=lambda row: row["parameters"][key]))
    return neighbors


def monthly_returns(trial_record):
    totals = {}
    for day, value in zip(trial_record["sessions"], trial_record["daily_returns"], strict=True):
        totals[day[:7]] = totals.get(day[:7], 0.0) + value
    return list(totals.items())


def regimes(trial_record, index_returns):
    totals = {}
    for day, pnl in zip(trial_record["sessions"], trial_record["daily_returns"], strict=True):
        if day not in index_returns:
            continue
        change = index_returns[day]
        label = "NIFTY up ≥1%" if change >= .01 else "NIFTY down ≥1%" if change <= -.01 else "NIFTY within ±1%"
        row = totals.setdefault(label, {"sessions": 0, "return": 0.0})
        row["sessions"] += 1
        row["return"] += pnl
    return totals


def stress_tests(root, target, winner, progress):
    request, capital = winner["request"], winner["capital"]
    results = []
    scenarios = [(f"{ticks} ticks slippage", {"slippage": ticks}) for ticks in (2, 4, 6, 10)]
    scenarios += [(f"{delay}-candle additional delay", {"entry_delay": delay}) for delay in (1, 2)]
    scenarios += [(f"{factor:g}× brokerage", {"brokerage_factor": factor}) for factor in (1.5, 2)]
    for index, (label, overrides) in enumerate(scenarios):
        progress(f"Execution stress · {label}")
        path = target / f"scenario-{index}"
        try:
            outcome = run_backtest(root, path, request, capital=capital, frozen=Path(winner["path"]),
                                   **overrides)
        except (OSError, ValueError) as error:
            results.append({"scenario": label, "pnl": None, "reason": str(error)})
            continue
        results.append({"scenario": label, "pnl":
                        metrics(path, outcome, None, request, capital)["net_pnl"]
                        if outcome["status"] == "complete" else None,
                        "reason": None if outcome["status"] == "complete" else "Incomplete replay evidence"})
    return results
