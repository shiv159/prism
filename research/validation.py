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
    if isinstance(capital, bool) or not isfinite(capital) or capital <= 0:
        raise ValueError("Capital must be finite and positive")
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
            if not isfinite(pnl):
                raise ValueError("Non-finite trade net P&L")
            daily[day] += pnl / capital
            evidence["trades"].append([day, pnl])
        evidence["daily_returns"] = list(daily.values())
        if adverse and (adverse / "finished.json").exists():
            stress = read(adverse / "finished.json")
            if stress["status"] == "complete":
                stress_rows = []
                for t in trade_rows(adverse):
                    pnl = float(t["net_pnl"])
                    if not isfinite(pnl):
                        raise ValueError("Non-finite stressed trade net P&L")
                    stress_rows.append([
                        datetime.fromtimestamp(int(t["exit_ts"]), IST).date().isoformat(), pnl
                    ])
                evidence["stress"] = stress_rows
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
    excluded_oos = {"weighted": 0, "sharpe": 0}
    excluded_ties = {"weighted": 0, "sharpe": 0}
    for split, (training, selected) in computed.items():
        complement = tuple(i for i in range(blocks) if i not in split)
        testing, held_out = computed[complement]
        finite_training = training[np.isfinite(training)]
        if len(finite_training) >= 2 and np.ptp(finite_training) > 0:
            top_training = np.max(finite_training)
            winners = np.flatnonzero(np.isfinite(training) & (training == top_training))
            if len(winners) != 1:
                excluded_ties["sharpe"] += 1
            else:
                winner = int(winners[0])
                finite = testing[np.isfinite(testing)]
                if len(finite) >= 2 and np.ptp(finite) > 0:
                    if not np.isfinite(testing[winner]):
                        excluded_oos["sharpe"] += 1
                    else:
                        results["sharpe"][split] = float(((finite < testing[winner]).sum() +
                                                           (finite == testing[winner]).sum() * .5) / len(finite))
        if (len({score for _, score in selected}) > 1
                and len({score for _, score in held_out}) > 1):
            if len(selected) >= 2 and selected[0][1] == selected[1][1]:
                excluded_ties["weighted"] += 1
            else:
                winner = selected[0][0]
                found = next((score for i, score in held_out if i == winner), None)
                if found is None:
                    excluded_oos["weighted"] += 1
                else:
                    ranks = np.array([score for _, score in held_out])
                    results["weighted"][split] = float(((ranks < found).sum() + (ranks == found).sum() * .5)
                                                       / len(ranks))
    from math import comb

    possible_splits = comb(blocks, blocks // 2)

    def summary(rows, possible, oos_dropped=0, ties_dropped=0):
        bins, edges = np.histogram(list(rows.values()), bins=10, range=(0, 1))
        notes = []
        if len(rows) < possible:
            notes.append("Some splits have tied, ineligible, or undefined ranks")
        if oos_dropped:
            notes.append(f"{oos_dropped} IS winner(s) were ineligible or undefined out-of-sample")
        if ties_dropped:
            notes.append(f"{ties_dropped} split(s) had tied top in-sample winners")
        return {"value": sum(value < .5 for value in rows.values()) / len(rows) if rows else None,
                "usable": len(rows), "total": possible,
                "excluded_oos": oos_dropped, "excluded_ties": ties_dropped,
                "histogram": [[float(edges[i]), int(count)] for i, count in enumerate(bins)],
                "reason": "; ".join(notes) if notes else None}

    shared = results["weighted"].keys() & results["sharpe"].keys()
    output = {name: summary(rows, possible_splits, excluded_oos[name], excluded_ties[name])
              for name, rows in results.items()}
    output["shared"] = {name: summary({s: rows[s] for s in shared}, possible_splits)
                        for name, rows in results.items()}
    return output


def bootstrap_indices(rng, sessions, draws, block):
    starts = rng.integers(sessions, size=(draws, (sessions + block - 1) // block))
    return ((starts[..., None] + np.arange(block)) % sessions).reshape(draws, -1)[:, :sessions]


def reality_check(values, benchmark, repetitions=5000, seed=42):
    values_arr = np.asarray(values, dtype=float)
    bench_arr = np.asarray(benchmark, dtype=float).reshape(-1, 1)
    if (values_arr.ndim != 2 or values_arr.size == 0 or len(values_arr) != len(bench_arr)
            or not np.all(np.isfinite(values_arr)) or not np.all(np.isfinite(bench_arr))):
        return {"value": None, "reason": "Non-finite or misaligned observations in returns or benchmark"}
    differences = values_arr - bench_arr
    observed = float(differences.mean(axis=0).max())
    centered = differences - differences.mean(axis=0)
    rng = np.random.default_rng(seed)
    block = max(2, round(len(values_arr) ** (1 / 3)))
    maxima = np.concatenate([
        centered[bootstrap_indices(rng, len(values_arr), min(32, repetitions - n), block)]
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
    series_arr = np.asarray(series, dtype=float)
    if series_arr.size == 0 or not np.all(np.isfinite(series_arr)):
        return {"drawdown_95": None, "bands": [], "reason": "Non-finite or empty return series"}
    rng = np.random.default_rng(seed)
    block = max(2, round(len(series_arr) ** (1 / 3)))
    offsets = np.unique(np.linspace(0, len(series_arr), min(101, len(series_arr) + 1), dtype=int))
    sampled = np.empty((repetitions, len(offsets)), dtype=float)
    drawdowns = np.empty(repetitions, dtype=float)
    chunk = 512
    for start in range(0, repetitions, chunk):
        draws = min(chunk, repetitions - start)
        paths = series_arr[bootstrap_indices(rng, len(series_arr), draws, block)].cumsum(axis=1)
        equity = 1.0 + np.column_stack([np.zeros(draws), paths])
        peaks = np.maximum.accumulate(equity, axis=1)
        drawdowns[start:start + draws] = np.where(peaks > 0, (peaks - equity) / peaks, 1.0).max(axis=1)
        sampled[start:start + draws] = equity[:, offsets] - 1.0
    bands = np.percentile(sampled, [5, 50, 95], axis=0)
    return {"drawdown_95": float(np.percentile(drawdowns, 95)),
            "bands": [[int(i), *map(float, bands[:, n])] for n, i in enumerate(offsets)]}


def trade_shuffle_monte_carlo(pnls, capital, repetitions=10000, seed=42):
    """Shuffle closed-trade P&L order without replacement (final return stays invariant)."""
    if isinstance(capital, bool) or not isfinite(capital) or capital <= 0:
        return {"backtest_drawdown": None, "drawdown_50": None, "drawdown_95": None,
                "drawdown_worst": None, "worst_5_multiple": None, "worst_case_multiple": None,
                "final_return": None, "trades": 0, "repetitions": 0, "histogram": [],
                "reason": "Capital must be finite and positive"}
    vals = np.asarray(pnls, dtype=float)
    if vals.size == 0 or not np.all(np.isfinite(vals)):
        return {"backtest_drawdown": None, "drawdown_50": None, "drawdown_95": None,
                "drawdown_worst": None, "worst_5_multiple": None, "worst_case_multiple": None,
                "final_return": None, "trades": 0, "repetitions": 0, "histogram": [],
                "reason": "Requires at least one finite closed trade"}
    if isinstance(repetitions, bool) or repetitions < 1:
        raise ValueError("repetitions must be a positive integer")
    base_eq = np.r_[capital, capital + vals.cumsum()]
    base_peak = np.maximum.accumulate(base_eq)
    backtest_dd = float(np.where(base_peak > 0, (base_peak - base_eq) / base_peak, 1.0).max())
    final_ret = float(vals.sum() / capital)

    rng = np.random.default_rng(seed)
    drawdowns = np.empty(repetitions, dtype=float)
    chunk = 512
    for start in range(0, repetitions, chunk):
        draws = min(chunk, repetitions - start)
        shuffled = rng.permuted(np.broadcast_to(vals, (draws, vals.size)).copy(), axis=1)
        equity = np.column_stack([np.full(draws, float(capital)), capital + shuffled.cumsum(axis=1)])
        peaks = np.maximum.accumulate(equity, axis=1)
        drawdowns[start:start + draws] = np.where(peaks > 0, (peaks - equity) / peaks, 1.0).max(axis=1)

    dd_50, dd_95 = map(float, np.percentile(drawdowns, [50, 95]))
    dd_worst = float(drawdowns.max())
    if np.ptp(drawdowns) == 0.0:
        histogram = [[float(drawdowns[0]), int(repetitions)]]
    else:
        counts, edges = np.histogram(drawdowns, bins=20)
        histogram = [[float((edges[i] + edges[i + 1]) / 2.0), int(count)]
                     for i, count in enumerate(counts)]
    return {
        "backtest_drawdown": backtest_dd,
        "drawdown_50": dd_50,
        "drawdown_95": dd_95,
        "drawdown_worst": dd_worst,
        "worst_5_multiple": (dd_95 / backtest_dd) if backtest_dd > 0 else None,
        "worst_case_multiple": (dd_worst / backtest_dd) if backtest_dd > 0 else None,
        "final_return": final_ret,
        "trades": int(vals.size),
        "repetitions": int(repetitions),
        "histogram": histogram,
        "reason": None,
    }


def risk_profile(series):
    """Descriptive daily-return risk metrics: annualized Sortino, historical 95% VaR/CVaR, histogram."""
    arr = np.asarray(series, dtype=float)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return {"sortino": None, "sortino_reason": "Non-finite or empty return series",
                "var_95": None, "cvar_95": None, "mean_return": None, "std_return": None,
                "sessions": 0, "histogram": []}
    mean_ret = float(arr.mean())
    std_ret = float(arr.std(ddof=1)) if len(arr) >= 2 else None
    downside = np.minimum(arr, 0.0)
    downside_dev = float(np.sqrt(np.mean(downside ** 2)))
    if len(arr) < 2:
        sortino, sortino_reason = None, "Requires at least 2 sessions"
    elif downside_dev <= 0.0:
        sortino, sortino_reason = None, "No negative daily returns"
    else:
        sortino, sortino_reason = float((mean_ret / downside_dev) * sqrt(252)), None
    var_95 = float(np.percentile(arr, 5))
    tail = arr[arr <= var_95]
    cvar_95 = float(tail.mean()) if tail.size else var_95
    if np.ptp(arr) == 0.0:
        histogram = [[float(arr[0]), int(len(arr))]]
    else:
        bins = min(20, max(5, len(arr)))
        counts, edges = np.histogram(arr, bins=bins)
        histogram = [[float((edges[i] + edges[i + 1]) / 2.0), int(count)]
                     for i, count in enumerate(counts)]
    return {"sortino": sortino, "sortino_reason": sortino_reason,
            "var_95": var_95, "cvar_95": cvar_95, "mean_return": mean_ret,
            "std_return": std_ret, "sessions": int(len(arr)), "histogram": histogram}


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
    if selected is not None and len(days) >= 1:
        report["risk_profile"] = risk_profile(values[:, selected])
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
