"""Deterministic scores for comparable training runs."""
from math import isfinite

DEFAULT_WEIGHTS = {"net_pnl": 25, "drawdown": 25, "consistency": 20,
                   "profit_factor": 15, "stressed_pnl": 15}


def validate_weights(weights):
    if set(weights) - set(DEFAULT_WEIGHTS):
        raise ValueError("Unknown score metric")
    if any(not isfinite(x) or x < 0 for x in weights.values()) or sum(weights.values()) <= 0:
        raise ValueError("Weights must be nonnegative and sum to more than zero")
    total = sum(weights.values())
    return {k: w / total for k, w in weights.items() if w}


def rank(rows, weights, minimum_trades, maximum_drawdown):
    active = validate_weights(weights)
    eligible, excluded = [], []
    for row in rows:
        reasons = []
        if not row.get("verified"):
            reasons.append("Incomplete evidence")
        if row["trades"] < minimum_trades:
            reasons.append("Too few trades")
        if row["drawdown"] > maximum_drawdown:
            reasons.append("Drawdown limit exceeded")
        for metric in active:
            if row.get(metric) is None or not isfinite(row[metric]):
                reasons.append(f"Undefined {metric}")
        if reasons:
            excluded.append(row | {"reasons": reasons})
        else:
            eligible.append(row)
    scored = []
    for row in eligible:
        contributions = {}
        for metric, weight in active.items():
            value = row[metric]
            values = [r[metric] for r in eligible]
            worse = sum((other > value if metric == "drawdown" else other < value) for other in values)
            tied = values.count(value)
            contributions[metric] = weight * (worse + tied / 2) / len(values)
        scored.append(row | {"contributions": contributions, "score": sum(contributions.values())})
    scored.sort(key=lambda r: (-r["score"], r["drawdown"], r["id"]))
    return {"ranked": scored, "excluded": excluded}
