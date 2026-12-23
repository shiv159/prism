"""Dated expiry mapping, cross-checking, and verified option view construction.

Uses the pinned OpenAlgo calendar and reference tables strictly through
``prism.core.reference`` and reuses ``quarantine_spikes`` from ``rebuild_options``.
Calendar expectations alone never mark a vendor series as verified.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
import math
from typing import Any, Literal

import pandas as pd

from prism.core.decisions import ts_to_ist_date
from prism.core.reference import calendar, reference
from prism.data.contract_planner import load_expiry_registry
from prism.data.rebuild_options import quarantine_spikes

_OHLC_COLS = ("open", "high", "low", "close")
_KEY_COLS = ("underlying", "expiry", "strike", "opt_type", "ts")
_VIEW_COLS = [
    "ts",
    "underlying",
    "expiry",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "strike",
    "opt_type",
    "lot_size",
    "tick_size",
    "strike_step",
    "fill_source",
    "estimated",
    "expiry_verified",
    "evidence_ref",
]


@dataclass(frozen=True)
class SessionContract:
    """Nearest eligible listed contract metadata for one trading session."""

    session_date: date
    expiry: date
    expiry_flag: Literal["WEEK", "MONTH"]
    is_monthly: bool
    lot_size: int
    strike_step: int
    tick_size: Decimal
    verified: bool = False
    evidence_source: str = ""
    evidence_ref: str = ""
    underlying: str = "NIFTY"
    series_refs: tuple[tuple[str, str], ...] = ()


def _as_date(val: str | date) -> date:
    return val if isinstance(val, date) else date.fromisoformat(str(val).strip())


def session_contracts(
    start_date: str | date,
    end_date: str | date,
    *,
    underlying: str = "NIFTY",
    exchange: str = "NFO",
    lookahead_days: int = 45,
) -> dict[str, SessionContract]:
    """Map each trading session in ``[start_date, end_date]`` to its nearest listed expiry.

    Looks ``lookahead_days`` past ``end_date`` so the final requested session always
    resolves its actual upcoming expiry. Returned entries start ``verified=False``
    until cross-checked against independent dated records.
    """
    start_dt = _as_date(start_date)
    end_dt = _as_date(end_date)
    if end_dt < start_dt:
        raise ValueError(f"end_date {end_dt} precedes start_date {start_dt}")
    if lookahead_days < 0:
        raise ValueError(f"lookahead_days must be >= 0, got {lookahead_days}")

    cal = calendar.default_calendar()
    tbl = reference.default_tables()
    u_norm = str(underlying).strip().upper()
    exch_norm = str(exchange).strip().upper()
    lookahead_end = end_dt + timedelta(days=int(lookahead_days))

    weekly_exp = set(
        tbl.expiries(u_norm, exch_norm, start_dt.isoformat(), lookahead_end.isoformat(), cal, series="weekly")
    )
    monthly_exp = set(
        tbl.expiries(u_norm, exch_norm, start_dt.isoformat(), lookahead_end.isoformat(), cal, series="monthly")
    )
    all_exp = sorted(weekly_exp | monthly_exp)

    out: dict[str, SessionContract] = {}
    day = start_dt
    while day <= end_dt:
        if cal.session(exch_norm, day):
            eligible = [exp for exp in all_exp if exp >= day]
            if not eligible:
                raise ValueError(
                    f"No listed {u_norm} expiry found on or after {day} within {lookahead_days}d lookahead"
                )
            nearest = eligible[0]
            is_monthly = nearest in monthly_exp
            flag: Literal["WEEK", "MONTH"] = "MONTH" if is_monthly else "WEEK"
            d_iso = day.isoformat()
            lot = int(tbl.lot_size(u_norm, exch_norm, d_iso, expiry=nearest.isoformat()))
            step = int(tbl.strike_step(u_norm, exch_norm, d_iso))
            tick = Decimal(str(tbl.tick_size(exch_norm, "index_option", d_iso)))
            out[d_iso] = SessionContract(
                session_date=day,
                underlying=u_norm,
                expiry=nearest,
                expiry_flag=flag,
                is_monthly=is_monthly,
                lot_size=lot,
                strike_step=step,
                tick_size=tick,
                verified=False,
            )
        day += timedelta(days=1)
    return out


def cross_check_contracts(
    contracts: Mapping[str, SessionContract],
    evidence_records: pd.DataFrame | Iterable[Mapping[str, Any]],
    *,
    underlying: str = "NIFTY",
) -> dict[str, SessionContract]:
    """Cross-check calendar-derived contracts against independent dated evidence records.

    Fails closed on disagreements, missing refs, or unverified/ambiguous statuses.
    """
    u_norm = str(underlying).strip().upper()
    registry = load_expiry_registry(evidence_records)
    updated: dict[str, SessionContract] = dict(contracts)

    for day_iso, sc in contracts.items():
        # A vendor series is eligible only for the expiry its dated evidence identifies.
        matches = {}
        for flag in ("WEEK", "MONTH"):
            rec = registry.get((day_iso, u_norm, flag, 1))
            if rec is None:
                continue
            if rec.verification_status != "VERIFIED" or rec.verified_expiry is None:
                if flag == sc.expiry_flag:
                    raise ValueError(f"Evidence for {day_iso} {flag}/1 is not VERIFIED")
                continue
            if rec.verified_expiry != sc.expiry.isoformat():
                if flag == sc.expiry_flag:
                    raise ValueError(f"Expiry mismatch for {day_iso} {flag}/1: calendar={sc.expiry}, evidence={rec.verified_expiry}")
                continue
            matches[flag] = rec
        if matches:
            primary = matches.get(sc.expiry_flag) or next(iter(matches.values()))
            updated[day_iso] = replace(
                sc, verified=True, evidence_source=primary.evidence_source,
                evidence_ref=primary.evidence_ref,
                series_refs=tuple((flag, rec.evidence_ref) for flag, rec in matches.items()),
            )
    return updated


def _valid_bar_mask(df: pd.DataFrame) -> pd.Series:
    def _num(col: str) -> pd.Series:
        return pd.to_numeric(df[col], errors="coerce")

    o, h, l, c = _num("open"), _num("high"), _num("low"), _num("close")
    v = _num("volume")
    strike = _num("strike")
    finite = (
        o.map(math.isfinite)
        & h.map(math.isfinite)
        & l.map(math.isfinite)
        & c.map(math.isfinite)
        & v.map(math.isfinite)
        & strike.map(math.isfinite)
    )
    return (
        finite
        & (l > 0.0)
        & (l <= pd.concat([o, c], axis=1).min(axis=1))
        & (h >= pd.concat([o, c], axis=1).max(axis=1))
        & (v >= 0.0)
        & (strike > 0.0)
    )


def build_option_view(
    raw_rolling_df: pd.DataFrame,
    spot_df: pd.DataFrame,
    contracts_by_day: Mapping[str, SessionContract],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Build a keyed REAL option view, deduplicating identical rows and quarantining conflicts/spikes."""
    if raw_rolling_df.empty:
        return (
            pd.DataFrame(columns=_VIEW_COLS),
            {
                "raw_row_count": 0,
                "duplicates_removed": 0,
                "conflicts_quarantined": 0,
                "spikes_quarantined": 0,
                "zero_volume_excluded": 0,
                "unmapped_rows": 0,
                "invalid_rows_quarantined": 0,
                "conflict_keys": [],
                "quarantined_rows": pd.DataFrame(),
                "missing_sessions": sorted(contracts_by_day.keys()),
                "verified": False,
            },
        )

    raw_count = int(len(raw_rolling_df))
    work = raw_rolling_df.copy().reset_index(drop=True)
    work["underlying"] = work["underlying"].astype(str).str.strip().str.upper()
    work["expiry_flag"] = work["expiry_flag"].astype(str).str.strip().str.upper()
    work["expiry_code"] = work["expiry_code"].astype(int)
    work["opt_type"] = (
        work["opt_type"]
        .astype(str)
        .str.strip()
        .str.upper()
        .replace({"CALL": "CE", "PUT": "PE"})
    )
    work["ts"] = work["ts"].astype("int64")
    work["strike"] = work["strike"].astype(float)
    work["_session_ist"] = [ts_to_ist_date(int(t)) for t in work["ts"]]

    quarantined_parts: list[pd.DataFrame] = []
    mapped_indices: list[Any] = []
    expiries: list[str] = []
    lots: list[int] = []
    ticks: list[float] = []
    steps: list[int] = []
    verified_flags: list[bool] = []
    refs: list[str] = []
    unmapped_indices: list[Any] = []
    # Without evidence retain the calendar series for unverified research only.
    sources = {day: dict(sc.series_refs) or {sc.expiry_flag: sc.evidence_ref}
               for day, sc in contracts_by_day.items()}
    inactive = 0
    dated_columns = [c for c in ("expiry", "expiry_date") if c in work]

    for idx, row in work.iterrows():
        sess = row["_session_ist"]
        sc = contracts_by_day.get(sess)
        flag = row["expiry_flag"]
        if sc and flag in ("WEEK", "MONTH") and flag not in sources[sess]:
            inactive += 1
            continue
        if (
            sc is None
            or row["underlying"] != sc.underlying
            or row["expiry_code"] != 1
            or flag not in sources[sess]
            or any(str(row[c])[:10] != sc.expiry.isoformat() for c in dated_columns if pd.notna(row[c]))
        ):
            unmapped_indices.append(idx)
            continue
        mapped_indices.append(idx)
        expiries.append(sc.expiry.isoformat())
        lots.append(sc.lot_size)
        ticks.append(float(sc.tick_size))
        steps.append(sc.strike_step)
        verified_flags.append(sc.verified)
        refs.append(sources[sess][flag])

    unmapped_count = len(unmapped_indices)
    if unmapped_indices:
        q_un = work.loc[unmapped_indices].copy()
        q_un["quarantine_reason"] = "unmapped_or_wrong_series"
        quarantined_parts.append(q_un)

    mapped = work.loc[mapped_indices].copy()
    if mapped.empty:
        q_all = pd.concat(quarantined_parts, ignore_index=True) if quarantined_parts else pd.DataFrame()
        return (
            pd.DataFrame(columns=_VIEW_COLS),
            {
                "raw_row_count": raw_count,
                "duplicates_removed": 0,
                "conflicts_quarantined": 0,
                "spikes_quarantined": 0,
                "zero_volume_excluded": 0,
                "unmapped_rows": unmapped_count,
                "invalid_rows_quarantined": 0,
                "conflict_keys": [],
                "quarantined_rows": q_all,
                "missing_sessions": sorted(contracts_by_day.keys()),
                "verified": False,
            },
        )

    mapped["expiry"] = expiries
    mapped["lot_size"] = lots
    mapped["tick_size"] = ticks
    mapped["strike_step"] = steps
    mapped["expiry_verified"] = verified_flags
    mapped["evidence_ref"] = refs

    # Separate invalid OHLC rows before conflict/spike checks.
    valid_mask = _valid_bar_mask(mapped)
    invalid_count = int((~valid_mask).sum())
    if invalid_count:
        q_inv = mapped.loc[~valid_mask].copy()
        q_inv["quarantine_reason"] = "invalid_ohlc"
        quarantined_parts.append(q_inv)
    mapped = mapped.loc[valid_mask].copy()

    # Exclude zero-volume bars from tradeable view.
    zv_mask = pd.to_numeric(mapped["volume"], errors="coerce").fillna(0.0) <= 0.0
    zv_count = int(zv_mask.sum())
    if zv_count:
        q_zv = mapped.loc[zv_mask].copy()
        q_zv["quarantine_reason"] = "zero_volume"
        quarantined_parts.append(q_zv)
    mapped = mapped.loc[~zv_mask].copy()

    # Key strictly by (underlying, expiry, strike, opt_type, ts).
    key_cols = list(_KEY_COLS)
    conflict_keys: list[tuple[Any, ...]] = []
    conflicts_quarantined = 0
    if not mapped.empty:
        dup_mask = mapped.duplicated(subset=key_cols, keep=False)
        if dup_mask.any():
            for key, grp in mapped.loc[dup_mask].groupby(key_cols, sort=False):
                if len(grp.loc[:, list(_OHLC_COLS)].drop_duplicates()) > 1:
                    conflict_keys.append(key if isinstance(key, tuple) else (key,))
        if conflict_keys:
            conflict_set = set(conflict_keys)
            c_idx = [i for i, r in mapped.iterrows() if tuple(r[c] for c in key_cols) in conflict_set]
            q_conf = mapped.loc[c_idx].copy()
            q_conf["quarantine_reason"] = "ohlc_conflict"
            quarantined_parts.append(q_conf)
            conflicts_quarantined = len(c_idx)
            mapped = mapped.drop(index=c_idx)

    before_dedup = len(mapped)
    if not mapped.empty:
        mapped = mapped.sort_values(key_cols, kind="mergesort").drop_duplicates(subset=key_cols, keep="first")
    duplicates_removed = before_dedup - len(mapped)

    # Reuse spike quarantine against Spot.
    spikes_quarantined = 0
    if not mapped.empty and not spot_df.empty:
        kept_parts: list[pd.DataFrame] = []
        for _, grp in mapped.groupby(["underlying", "expiry", "strike", "opt_type"], sort=True):
            checked = quarantine_spikes(grp, spot_df)
            q_mask = checked["quarantined"].to_numpy(dtype=bool)
            if q_mask.any():
                q_sp = checked.loc[q_mask].copy()
                q_sp["quarantine_reason"] = "spike"
                quarantined_parts.append(q_sp)
                spikes_quarantined += int(q_mask.sum())
            clean = checked.loc[~q_mask].copy()
            if not clean.empty:
                kept_parts.append(clean)
        mapped = pd.concat(kept_parts, ignore_index=True) if kept_parts else mapped.iloc[0:0].copy()

    if not mapped.empty:
        for col in ("open", "high", "low", "close", "volume"):
            mapped[col] = mapped[col].astype(float)
        mapped["fill_source"] = "REAL"
        mapped["estimated"] = False
        view = (
            mapped[_VIEW_COLS]
            .sort_values(["ts", "underlying", "expiry", "strike", "opt_type"], kind="mergesort")
            .reset_index(drop=True)
        )
    else:
        view = pd.DataFrame(columns=_VIEW_COLS)

    q_all = pd.concat(quarantined_parts, ignore_index=True) if quarantined_parts else pd.DataFrame()
    # Only surviving tradable rows contribute to session coverage.
    matched_sessions = set(mapped["_session_ist"])
    missing_sessions = sorted(set(contracts_by_day) - matched_sessions)
    all_verified = bool(
        matched_sessions
        and not missing_sessions
        and all(contracts_by_day[s].verified for s in matched_sessions)
        and spikes_quarantined == 0
        and conflicts_quarantined == 0
        and unmapped_count == 0
        and invalid_count == 0
    )
    audit: dict[str, Any] = {
        "raw_row_count": raw_count,
        "non_active_series_rows_filtered": inactive,
        "duplicates_removed": duplicates_removed,
        "conflicts_quarantined": conflicts_quarantined,
        "spikes_quarantined": spikes_quarantined,
        "zero_volume_excluded": zv_count,
        "unmapped_rows": unmapped_count,
        "invalid_rows_quarantined": invalid_count,
        "conflict_keys": conflict_keys,
        "quarantined_rows": q_all,
        "missing_sessions": missing_sessions,
        "verified": all_verified,
    }
    return view, audit


def check_held_strike_coverage(
    option_view_df: pd.DataFrame,
    *,
    underlying: str,
    expiry: str,
    strike: float,
    opt_type: str,
    expected_ts: Iterable[int],
) -> dict[str, Any]:
    """Check continuous coverage for one exact dated contract without substituting strikes."""
    expected = [int(t) for t in expected_ts]
    if option_view_df.empty:
        present: set[int] = set()
    else:
        mask = (
            (option_view_df["underlying"].astype(str).str.upper() == str(underlying).upper())
            & (option_view_df["expiry"].astype(str) == str(expiry))
            & (option_view_df["strike"].astype(float) == float(strike))
            & (option_view_df["opt_type"].astype(str).str.upper() == str(opt_type).upper())
        )
        present = set(option_view_df.loc[mask, "ts"].astype(int).tolist())
    missing = [t for t in expected if t not in present]
    return {
        "underlying": str(underlying).upper(),
        "expiry": str(expiry),
        "strike": float(strike),
        "opt_type": str(opt_type).upper(),
        "expected_bars": len(expected),
        "covered_bars": len(expected) - len(missing),
        "missing_bars": len(missing),
        "missing_ts": missing,
        "complete": bool(expected) and len(missing) == 0,
        "substituted": False,
    }


__all__ = [
    "SessionContract",
    "build_option_view",
    "check_held_strike_coverage",
    "cross_check_contracts",
    "session_contracts",
]
