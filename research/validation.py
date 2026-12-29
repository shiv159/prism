"""Session-aligned research evidence and advisory diagnostics."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations
from math import e, isfinite, sqrt
from statistics import NormalDist

import numpy as np

from research.data import publish
from research.optimize import rank
from research.service import read, trade_rows

DEFAULT_PROFILE = {
    "pbo": [0.10, 0.20], "reality_check": [0.05, 0.10],
    "dsr": [0.95, 0.90], "forward": [0.75, 0.50],
    "stability": [0.80, 0.60], "drawdown": [15, 25],
}
DEFAULT_SIMULATION = {"blocks": 16, "bootstrap": 5000, "monte_carlo": 10000, "seed": 42}
IST = timezone(timedelta(hours=5, minutes=30))
NORMAL = NormalDist()


def capture(folder, result, spec, capital, adverse=None):
    sessions = result["coverage"]["expected_sessions"]
    evidence = {"request": spec, "status": result["status"], "capital": capital,
                "sessions": sessions, "trades": [], "stress": None, "daily_returns": None}
    if result["status"] == "complete":
        trades = trade_rows(folder)
        daily = dict.fromkeys(sessions, 0.0)
        for trade in sorted(trades, key=lambda row: int(row["exit_ts"])):
            day = datetime.fromtimestamp(int(trade["exit_ts"]), IST).date().isoformat()
            if day not in daily:
                raise ValueError("Trade exits outside the verified session calendar")
            pnl = float(trade["net_pnl"])
            daily[day] += pnl / capital
            evidence["trades"].append([day, pnl])
        evidence["daily_returns"] = list(daily.values())
        if adverse and (adverse / "finished.json").exists():
            stress = read(adverse / "finished.json")
            if stress["status"] == "complete":
                evidence["stress"] = [
                    [datetime.fromtimestamp(int(t["exit_ts"]), IST).date().isoformat(),
                     float(t["net_pnl"])] for t in trade_rows(adverse)
                ]
    publish(folder / "trial.json", evidence)


def sharpe(values):
    sd = values.std(axis=0, ddof=1)
    return np.divide(values.mean(axis=0), sd, out=np.full_like(sd, np.nan), where=sd > 0)


def trade_metrics(trial, days):
    vals = np.array([pnl for day, pnl in trial["trades"] if day in days])
    months = dict.fromkeys({day[:7] for day in days}, 0.0)
    for day, pnl in trial["trades"]:
        if day in days:
            months[day[:7]] += pnl
    equity = np.r_[trial["capital"], trial["capital"] + vals.cumsum()]
    peak = np.maximum.accumulate(equity)
    losses = -vals[vals < 0].sum()
    return {"net_pnl": float(vals.sum()), "trades": len(vals), "verified": True,
            "drawdown": float(((peak - equity) / peak).max() * 100),
            "consistency": sum(v > 0 for v in months.values()) / len(months) if months else 0,
            "profit_factor": float(vals[vals > 0].sum() / losses) if losses else None,
            "stressed_pnl": sum(p for d, p in trial["stress"] if d in days)
            if trial["stress"] is not None else None}


def overfitting(days, trials, values, settings, blocks, progress=None):
    partitions = np.array_split(np.arange(len(days)), blocks)
    results = {"weighted": {}, "sharpe": {}}
    computed = {}
    day_index = {day: n for n, day in enumerate(days)}
    months = sorted({day[:7] for day in days})
    month_index = {month: n for n, month in enumerate(months)}
    session_months = np.array([month_index[day[:7]] for day in days])
    tapes = []
    for trial in trials:
        sessions, pnl = zip(*trial["trades"]) if trial["trades"] else ([], [])
        stress_days, stress_pnl = zip(*trial["stress"]) if trial["stress"] else ([], [])
        tapes.append((np.array([day_index[d] for d in sessions], dtype=int),
                      np.asarray(pnl), np.array([day_index[d] for d in stress_days], dtype=int),
                      np.asarray(stress_pnl), trial["capital"], trial["stress"] is not None))
    for n, split in enumerate(combinations(range(blocks), blocks // 2)):
        if progress and n % 256 == 0:
            progress(f"Ranking overfitting split {n + 1}")
        indices = np.concatenate([partitions[i] for i in split])
        mask = np.zeros(len(days), dtype=bool)
        mask[indices] = True
        covered_months = len(np.unique(session_months[indices]))
        rows = []
        for i, (sessions, pnl, stress_days, stress_pnl, capital, has_stress) in enumerate(tapes):
            keep = mask[sessions]
            trades = pnl[keep]
            equity = np.r_[capital, capital + trades.cumsum()]
            peak = np.maximum.accumulate(equity)
            gains = trades[trades > 0].sum()
            losses = -trades[trades < 0].sum()
            monthly = np.bincount(session_months[sessions[keep]], weights=trades, minlength=len(months))
            rows.append({"id": i, "net_pnl": round(float(trades.sum()), 2), "trades": len(trades),
                         "verified": True, "drawdown": float(((peak - equity) / peak).max() * 100),
                         "profit_factor": gains / losses if losses else None,
                         "consistency": int((monthly > 0).sum()) / covered_months,
                         "stressed_pnl": round(float(stress_pnl[mask[stress_days]].sum()), 2)
                         if has_stress else None})
        ranked = rank(rows, settings["weights"], settings["minimum_trades"], settings["maximum_drawdown"])["ranked"]
        computed[split] = (sharpe(values[indices]), [(row["id"], row["score"]) for row in ranked])
    for split, (training, selected) in computed.items():
        complement = tuple(i for i in range(blocks) if i not in split)
        testing, held_out = computed[complement]
        finite_training = training[np.isfinite(training)]
        if len(finite_training) >= 2 and np.ptp(finite_training) > 0:
            winner = int(np.nanargmax(training))
            finite = testing[np.isfinite(testing)]
            if len(finite) >= 2 and np.ptp(finite) > 0 and np.isfinite(testing[winner]):
                results["sharpe"][split] = float(((finite < testing[winner]).sum() +
                                                   (finite == testing[winner]).sum() * .5) / len(finite))
        if (len({score for _, score in selected}) > 1
                and len({score for _, score in held_out}) > 1):
            winner = selected[0][0]
            found = next((score for i, score in held_out if i == winner), None)
            if found is not None:
                ranks = np.array([score for _, score in held_out])
                results["weighted"][split] = float(((ranks < found).sum() + (ranks == found).sum() * .5)
                                                   / len(ranks))
    from math import comb

    def summary(rows, possible):
        bins, edges = np.histogram(list(rows.values()), bins=10, range=(0, 1))
        return {"value": sum(value < .5 for value in rows.values()) / len(rows) if rows else None,
                "usable": len(rows), "total": possible,
                "histogram": [[float(edges[i]), int(count)] for i, count in enumerate(bins)],
                "reason": "Some splits have tied, ineligible, or undefined ranks"
                if len(rows) < possible else None}

    shared = results["weighted"].keys() & results["sharpe"].keys()
    output = {name: summary(rows, comb(blocks, blocks // 2)) for name, rows in results.items()}
    output["shared"] = {name: summary({s: rows[s] for s in shared}, len(shared))
                        for name, rows in results.items()}
    return output


def bootstrap_indices(rng, sessions, draws, block):
    starts = rng.integers(sessions, size=(draws, (sessions + block - 1) // block))
    return ((starts[..., None] + np.arange(block)) % sessions).reshape(draws, -1)[:, :sessions]


def reality_check(values, benchmark, repetitions=5000, seed=42):
    differences = values - np.asarray(benchmark).reshape(-1, 1)
    observed = float(differences.mean(axis=0).max())
    centered = differences - differences.mean(axis=0)
    rng = np.random.default_rng(seed)
    block = max(2, round(len(values) ** (1 / 3)))
    maxima = np.concatenate([
        centered[bootstrap_indices(rng, len(values), min(32, repetitions - n), block)]
        .mean(axis=1).max(axis=1) for n in range(0, repetitions, 32)
    ])
    bins, edges = np.histogram(maxima, bins=25)
    return {"value": float((1 + (maxima >= observed).sum()) / (repetitions + 1)),
            "observed": observed, "block_sessions": block, "repetitions": repetitions,
            "histogram": [[float(edges[i]), int(count)] for i, count in enumerate(bins)]}


def deflated_sharpe(values, selected):
    ratios = sharpe(values)
    valid = np.isfinite(ratios)
    if selected is None or valid.sum() < 2 or not valid[selected] or len(values) < 4:
        return {"value": None, "reason": "Requires a selected variant and comparable Sharpe estimates"}
    correlation = np.corrcoef(values[:, valid], rowvar=False)
    effective = max(1.0, float(valid.sum() ** 2 / np.square(correlation).sum()))
    sr = float(ratios[selected])
    series = values[:, selected]
    standardized = (series - series.mean()) / series.std()
    skew = float(np.mean(standardized ** 3))
    kurtosis = float(np.mean(standardized ** 4))
    variance = 1 - skew * sr + (kurtosis - 1) * sr * sr / 4

    def confidence(trials):
        count = max(2, trials)
        benchmark = min(1, trials - 1) * float(ratios[valid].std(ddof=1)) * (
            (1 - 0.577215665) * NORMAL.inv_cdf(1 - 1 / count) +
            0.577215665 * NORMAL.inv_cdf(1 - 1 / (count * e)))
        return benchmark, NORMAL.cdf((sr - benchmark) * sqrt((len(values) - 1) / variance))

    if variance <= 0 or not isfinite(variance):
        return {"value": None, "reason": "Sharpe sampling variance is undefined"}
    benchmark, dsr = confidence(effective)
    return {"value": dsr, "observed": sr * sqrt(252), "benchmark": benchmark * sqrt(252),
            "effective_trials": effective, "all_trials_confidence": confidence(int(valid.sum()))[1]}


def monte_carlo(series, repetitions=10000, seed=42):
    rng = np.random.default_rng(seed)
    paths = series[bootstrap_indices(rng, len(series), repetitions,
                                    max(2, round(len(series) ** (1 / 3))))].cumsum(axis=1)
    equity = 1 + np.column_stack([np.zeros(repetitions), paths])
    peaks = np.maximum.accumulate(equity, axis=1)
    drawdowns = ((peaks - equity) / peaks).max(axis=1)
    offsets = np.unique(np.linspace(0, len(series), min(101, len(series) + 1), dtype=int))
    bands = np.percentile(equity[:, offsets] - 1, [5, 50, 95], axis=0)
    return {"drawdown_95": float(np.percentile(drawdowns, 95)),
            "bands": [[int(i), *map(float, bands[:, n])] for n, i in enumerate(offsets)]}


def analyze(trials, settings, selected_id=None, benchmarks=None, progress=None,
            simulation=None):
    simulation = DEFAULT_SIMULATION | (simulation or {})
    complete = [t for t in trials if t.get("daily_returns") is not None]
    if not complete:
        return {"trial_count": len(trials), "usable_trials": 0, "reason": "No verified trial returns"}
    days = complete[0]["sessions"]
    comparable = [t for t in complete if t["sessions"] == days]
    values = np.column_stack([t["daily_returns"] for t in comparable])
    selected = next((i for i, t in enumerate(comparable) if t.get("id") == selected_id), None)
    report = {"trial_count": len(trials), "usable_trials": len(comparable), "sessions": len(days),
              "start": days[0] if days else None, "end": days[-1] if days else None,
              "preliminary": len(days) < 252}
    if len(days) < 20:
        return report | {"reason": "Fewer than 20 verified sessions for statistical diagnostics"}
    blocks = min(simulation["blocks"], 16 if len(days) >= 750 else 8 if len(days) >= 240 else 4)
    if len(comparable) >= 2:
        report["pbo"] = overfitting(days, comparable, values, settings, blocks, progress)
        report["dsr"] = deflated_sharpe(values, selected)
    else:
        report["pbo"] = {"reason": "Requires at least two comparable variants in the family"}
        report["dsr"] = {"value": None, "reason": "Requires comparable trial Sharpe estimates"}
    arguments = {"repetitions": simulation["bootstrap"], "seed": simulation["seed"]}
    report["benchmarks"] = {"zero": reality_check(values, np.zeros(len(days)), **arguments)}
    for name in ("risk_free", "nifty"):
        source = (benchmarks or {}).get(name, {})
        report["benchmarks"][name] = (
            reality_check(values, [source[d] for d in days], **arguments) if all(d in source for d in days)
            else {"value": None, "reason": "Benchmark observations are missing for this window"}
        )
    if selected is not None:
        report["monte_carlo"] = monte_carlo(values[:, selected], simulation["monte_carlo"], simulation["seed"])
    return report
