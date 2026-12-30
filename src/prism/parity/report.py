"""Compare timestamped decision streams."""

from prism.core.decisions import ts_to_ist_date


def compare_decisions(expected, observed):
    def keyed(rows):
        return {r["ts"]: {k: r[k] for k in ("ts", "as_of_ts", "signal")} for r in rows}

    left, right = keyed(expected), keyed(observed)
    if len(left) != len(expected) or len(right) != len(observed):
        raise ValueError("duplicate decision")
    rows = []
    for ts in sorted(left.keys() | right.keys()):
        a, b = left.get(ts), right.get(ts)
        if a == b:
            change = "match"
        elif not a or not b:
            change = "missing" if a else "extra"
        elif bool(a["signal"]) != bool(b["signal"]):
            change = "suppression" if a["signal"] else "addition"
        else:
            change = "timing" if a["signal"] == b["signal"] else "signal"
        rows.append(
            dict(
                session=ts_to_ist_date(ts), ts=ts, expected=a, observed=b, change=change
            )
        )
    diffs = [r for r in rows if r["change"] != "match"]
    n = len(rows)
    return dict(
        denominator=n,
        matches=n - len(diffs),
        match_rate=(n - len(diffs)) / n if n else None,
        first_divergence=diffs[0]["ts"] if diffs else None,
        verdict="FAIL"
        if diffs
        else "PASS"
        if n and any(r["signal"] for r in expected)
        else "UNMEASURED",
        rows=rows,
    )
