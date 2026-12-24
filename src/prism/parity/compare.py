"""Full outer comparison. Signed differences are right minus left."""

import json
import math
from pathlib import Path

import pandas as pd

from .sources import KEY, OHLC, read_snapshot


def _prepare(df):
    fields = OHLC + ["oi", "volume"]
    bars = df[KEY + fields + ["revision", "available_at", "native_ts"]].copy()
    unique = bars.drop_duplicates(KEY + fields)
    conflicts = unique[unique.duplicated(KEY, keep=False)].drop_duplicates(KEY)
    bars["conflict"] = bars.set_index(KEY).index.isin(conflicts.set_index(KEY).index)
    bars["observation"] = bars.groupby(KEY).cumcount()
    lag = (
        pd.to_numeric(df["available_at"].dropna())
        - df["end_ts"].loc[df["available_at"].notna()]
    )
    if not all(math.isfinite(v) and v >= 0 for v in lag):
        raise ValueError("Availability must be epoch seconds at or after bar close")
    return bars, dict(
        publication_lag_s=dict(
            observations=len(lag),
            missing=len(df) - len(lag),
            p95=float(lag.quantile(0.95)) if len(lag) else None,
            p99=float(lag.quantile(0.99)) if len(lag) else None,
            over_five_seconds=int((lag > 5).sum()),
        ),
        source=df.attrs,
        rows=len(df),
        duplicates=int(df.duplicated(KEY).sum()),
        conflicts=len(conflicts),
        revisions=list(df.revision.astype(str).unique()),
    )


def _compare(left, right):
    a, la = _prepare(left)
    b, rb = _prepare(right)
    rows = a.merge(
        b,
        on=KEY + ["observation"],
        how="outer",
        indicator=True,
        suffixes=("_left", "_right"),
    )
    first = rows.observation.eq(0)
    paired = first & rows._merge.eq("both")
    valid = paired & ~rows.conflict_left.eq(True) & ~rows.conflict_right.eq(True)
    summary = dict(
        left=la,
        right=rb,
        matched=int(paired.sum()),
        missing=int((first & rows._merge.eq("left_only")).sum()),
        extra=int((first & rows._merge.eq("right_only")).sum()),
    )
    exact = valid.copy()
    for field in OHLC:
        diff = (rows[field + "_right"] - rows[field + "_left"]).where(valid)
        exact &= diff.eq(0)
        rows[field + "_delta"] = diff
        rows[field + "_abs"] = diff.abs()
        tick = left.attrs.get("tick_size")
        if tick and tick == right.attrs.get("tick_size"):
            rows[field + "_ticks"] = diff / tick
        summary[field] = {
            kind: {
                name: float(values.quantile(q)) if values.count() else None
                for name, q in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("max", 1))
            }
            for kind, values in (("signed", diff), ("absolute", diff.abs()))
        }
    summary["exact_ohlc"] = int(exact.sum())
    summary["valid_pairs"] = int(valid.sum())
    summary["exact_rate"] = float(exact.sum() / valid.sum()) if valid.any() else None
    same = exact.copy()
    for field in ("oi", "volume"):
        keys = [field + "_unit"] + (["volume_basis"] if field == "volume" else [])
        comparable = all(
            left.attrs.get(k) not in (None, "", "unknown")
            and left.attrs[k] == right.attrs.get(k)
            for k in keys
        )
        x, y = rows[field + "_left"], rows[field + "_right"]
        available = valid & x.notna() & y.notna() & comparable
        failed = available & x.ne(y)
        rows[field + "_delta"] = (y - x).where(available)
        rows[field + "_status"] = "unavailable"
        rows.loc[available, field + "_status"] = "equal"
        rows.loc[failed, field + "_status"] = "different"
        same &= ~failed & x.isna().eq(y.isna())
        summary[field] = dict(
            unavailable=int((paired & ~available).sum()),
            failed=int(failed.sum()),
            equal=int((available & ~failed).sum()),
        )
    return summary, rows[~same | rows.duplicated(KEY, keep=False)]


def compare_bars(left: pd.DataFrame, right: pd.DataFrame) -> dict:
    return _compare(left, right)[0]


def run(left: Path, right: Path, out: Path) -> int:
    summary, differences = _compare(read_snapshot(left), read_snapshot(right))
    out.mkdir(parents=True, exist_ok=False)
    differences.to_csv(out / "differences.csv", index=False)
    (out / "summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8"
    )
    return 0
