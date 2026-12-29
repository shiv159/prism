"""Run an explicit parameter grid and chronological forward windows."""
from calendar import monthrange
from datetime import date
from itertools import product
from math import prod

from research.optimize import rank, validate_weights
from research.service import metrics, run_backtest


def shift(day, count):
    offset = day.year * 12 + day.month - 1 + count
    year, month = divmod(offset, 12)
    return date(year, month + 1, 1)


def end_month(day):
    return day.replace(day=monthrange(day.year, day.month)[1])


def experiment(root, folder, request, progress):
    spec = request["run"]
    grid = request["grid"]
    validate_weights(request["weights"])
    if not 1 <= prod(len(values) for values in grid.values()) <= 128:
        raise ValueError("Choose between 1 and 128 variants per experiment")
    if request["walk_forward"]:
        start = date.fromisoformat(spec["start"])
        if start.day != 1 or spec["end"] != end_month(shift(start, 59)).isoformat():
            raise ValueError("Walk-forward uses 60 full calendar months")
    variants = [dict(zip(grid, values, strict=True)) for values in product(*grid.values())]
    initial = 50000
    forward_cash = initial
    peak = initial
    folds = []

    def train(prefix, item):
        rows = []
        for n, variant in enumerate(variants):
            progress(f"{prefix}: training variant {n + 1}/{len(variants)}")
            job = item | {"parameters": item.get("parameters", {}) | variant}
            trial = folder / prefix / f"variant-{n:03}"
            result = run_backtest(root, trial, job, capital=initial)
            stress = None
            if result["status"] == "complete" and request["weights"].get("stressed_pnl", 0):
                progress(f"{prefix}: stressing variant {n + 1}/{len(variants)}")
                adverse = trial.parent / f"{trial.name}-stress"
                adverse_result = run_backtest(root, adverse, job, slippage=4, capital=initial)
                if adverse_result["status"] == "complete":
                    stress = metrics(adverse, adverse_result, None, job, initial)["net_pnl"]
            rows.append(metrics(trial, result, stress, job, initial))
        return rank(rows, request["weights"], request["minimum_trades"], request["maximum_drawdown"])

    if not request["walk_forward"]:
        return train("training", spec) | {"status": "complete",
                                           "drawdown_basis": "closed_trade_equity"}
    start = date.fromisoformat(spec["start"])
    for n in range(8):
        train_begin = shift(start, n * 3)
        train_end = end_month(shift(train_begin, 23))
        test_begin = shift(train_begin, 24)
        test_end = end_month(shift(test_begin, 2))
        if forward_cash <= 0:
            folds.append({
                "status": "skipped",
                "reason": "non_positive_capital",
                "test_start": str(test_begin),
                "test_end": str(test_end),
                "opening_cash": forward_cash,
            })
            return {"folds": folds, "status": "incomplete", "holdout": "sealed",
                    "drawdown_basis": "closed_trade_equity"}
        selection = train(f"fold-{n}", spec | {"start": train_begin.isoformat(), "end": train_end.isoformat()})
        fold = {"selection": selection, "test_start": str(test_begin), "test_end": str(test_end),
                "opening_cash": forward_cash}
        if not selection["ranked"]:
            fold.update(status="skipped", reason="no_eligible_training_variant")
            folds.append(fold)
            return {"folds": folds, "status": "incomplete", "holdout": "sealed",
                    "drawdown_basis": "closed_trade_equity"}
        progress(f"Fold {n + 1}/8: forward test")
        job = spec | {"start": str(test_begin), "end": str(test_end),
                      "parameters": selection["ranked"][0]["parameters"]}
        target = folder / f"fold-{n}/forward"
        result = run_backtest(root, target, job, capital=forward_cash)
        score = metrics(target, result, None, job, forward_cash)
        fold["test"] = score
        if not score["verified"]:
            fold["status"] = "incomplete"
            folds.append(fold)
            return {"folds": folds, "status": "incomplete", "holdout": "sealed",
                    "drawdown_basis": "closed_trade_equity"}
        forward_cash = round(forward_cash + score["net_pnl"], 2)
        peak = max(peak, forward_cash)
        fold.update(status="complete", closing_cash=forward_cash, peak_at_quarter_end=peak)
        folds.append(fold)
    selection = train("final-training", spec | {"start": str(shift(start, 24)),
                                               "end": str(end_month(shift(start, 47)))})
    final = None
    if selection["ranked"] and request["open_holdout"]:
        progress("Evaluating the final holdout")
        job = spec | {"start": str(shift(start, 48)), "parameters": selection["ranked"][0]["parameters"]}
        target = folder / "holdout"
        result = run_backtest(root, target, job, capital=initial)
        final = metrics(target, result, None, job, initial)
    holdout_failed = request["open_holdout"] and (final is None or not final["verified"])
    status = "complete" if selection["ranked"] and not holdout_failed else "incomplete"
    return {"folds": folds, "final_selection": selection, "holdout": final or "sealed",
            "status": status, "drawdown_basis": "closed_trade_equity"}
