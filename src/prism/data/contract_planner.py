"""Offline Phase 1 contract planning, expiry verification, coverage, and reconstruction.

No network calls, broker clients, credentials, or DuckDB writes.
Reuses existing pure Spot rules (`orb.py`, `ema.py`, `strike.py`) and
`rebuild_options.py` while keeping unverified rolling rows and synthetic bars
out of backtests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import math
from pathlib import Path
from typing import Any

import pandas as pd

from prism.core.decisions import evaluate_exit_trigger, ts_to_ist_time as _ts_to_ist_time, validate_cutoffs
from prism.core.registry import StrategyDefinition, evaluate_definition
from prism.core.strike import resolve_option_strike
from prism.data.rebuild_options import quarantine_spikes, rebuild_contract

IST = timezone(timedelta(hours=5, minutes=30))
NIFTY_SECURITY_ID = "13"
VALID_VERIFICATION_STATUSES = frozenset({"VERIFIED", "AMBIGUOUS", "UNVERIFIED"})
DISALLOWED_EVIDENCE = frozenset(
    {"", "assumed", "inferred", "unverified", "sdk_only", "candidate", "unknown", "todo", "none"}
)
DEFAULT_STRATEGIES: tuple[tuple[str, str], ...] = (("ORB", "orb"), ("EMA", "ema"))
_REBUILD_COLS = [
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
    "fill_source",
    "estimated",
]
_OHLC_COLS = ("open", "high", "low", "close")


class UnverifiedExpiryError(ValueError):
    """Raised when rolling option rows lack valid independent expiry verification."""


@dataclass(frozen=True)
class ExpiryVerification:
    session_ist: str
    underlying: str
    expiry_flag: str
    expiry_code: int
    verified_expiry: str | None
    verification_status: str
    evidence_source: str = ""
    evidence_ref: str = ""


@dataclass(frozen=True)
class ReconstructionResult:
    combined: pd.DataFrame
    by_symbol: dict[str, pd.DataFrame]
    audit: dict[str, Any]
    quarantined_rows: pd.DataFrame = field(default_factory=pd.DataFrame)


RegistryKey = tuple[str, str, str, int]


def _ist_date_str(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(IST).date().isoformat()


def _ist_hhmm(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(IST).strftime("%H:%M")


def _check_iso_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise UnverifiedExpiryError(f"Invalid {label} date: {value!r}") from exc


def format_dhan_strike(offset: int) -> str:
    return "ATM" + (f"{int(offset):+d}" if int(offset) else "")


def format_option_symbol(
    underlying: str, expiry: date | str, strike: float | int, opt_type: str
) -> str:
    exp = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry))
    return f"{underlying}{exp:%d%b%y}{int(round(float(strike)))}{opt_type}".upper()


def dhan_offset_for_strike(strike: int | float, spot_close: float, step: int, side: str) -> int:
    """Signed Dhan rolling offset relative to ATM (ATM+k = higher strike, ATM-k = lower strike)."""
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")
    strike_dec = Decimal(str(strike))
    step_dec = Decimal(str(step))
    if strike_dec % step_dec != 0:
        raise ValueError(f"strike {strike} is not a multiple of step {step}")
    atm = resolve_option_strike(spot_close, step, side, 0)  # type: ignore[arg-type]
    return int((strike_dec - Decimal(atm)) / step_dec)


def _registry_key(
    session_ist: str, underlying: str, expiry_flag: str, expiry_code: int
) -> RegistryKey:
    return (
        str(session_ist).strip(),
        str(underlying).strip().upper(),
        str(expiry_flag).strip().upper(),
        int(expiry_code),
    )


def load_expiry_registry(
    source: Iterable[ExpiryVerification | Mapping[str, Any]] | pd.DataFrame | Path | str,
) -> dict[RegistryKey, ExpiryVerification]:
    """Validate and index independent expiry verification records (fail-closed)."""
    if isinstance(source, (str, Path)):
        df = pd.read_csv(source, dtype=str, keep_default_na=False)
        items: list[ExpiryVerification | Mapping[str, Any]] = df.to_dict(orient="records")
    elif isinstance(source, pd.DataFrame):
        items = source.to_dict(orient="records")
    else:
        items = list(source)

    registry: dict[RegistryKey, ExpiryVerification] = {}
    for item in items:
        if isinstance(item, ExpiryVerification):
            rec = item
        else:
            raw_exp = str(item.get("verified_expiry", "") or "").strip()
            rec = ExpiryVerification(
                session_ist=str(item["session_ist"]).strip(),
                underlying=str(item["underlying"]).strip().upper(),
                expiry_flag=str(item["expiry_flag"]).strip().upper(),
                expiry_code=int(item["expiry_code"]),
                verified_expiry=raw_exp or None,
                verification_status=str(item.get("verification_status", "UNVERIFIED"))
                .strip()
                .upper(),
                evidence_source=str(item.get("evidence_source", "") or "").strip(),
                evidence_ref=str(item.get("evidence_ref", "") or "").strip(),
            )

        session_dt = _check_iso_date(rec.session_ist, "session_ist")
        status = rec.verification_status.upper()
        if status not in VALID_VERIFICATION_STATUSES:
            raise UnverifiedExpiryError(
                f"Invalid verification_status {rec.verification_status!r} for {rec.session_ist}"
            )
        normalized_exp: str | None = None
        if rec.verified_expiry:
            exp_dt = _check_iso_date(rec.verified_expiry, "verified_expiry")
            if exp_dt < session_dt:
                raise UnverifiedExpiryError(
                    f"verified_expiry {exp_dt} is before session {session_dt}"
                )
            normalized_exp = exp_dt.isoformat()

        if status == "VERIFIED":
            if normalized_exp is None:
                raise UnverifiedExpiryError(
                    f"VERIFIED record for {rec.session_ist} missing verified_expiry"
                )
            if rec.evidence_source.strip().lower() in DISALLOWED_EVIDENCE:
                raise UnverifiedExpiryError(
                    f"Disallowed or missing evidence_source {rec.evidence_source!r} "
                    f"for {rec.session_ist}"
                )
            if not rec.evidence_ref.strip():
                raise UnverifiedExpiryError(
                    f"Missing evidence_ref for VERIFIED record on {rec.session_ist}"
                )

        normalized = ExpiryVerification(
            session_ist=session_dt.isoformat(),
            underlying=rec.underlying.upper(),
            expiry_flag=rec.expiry_flag.upper(),
            expiry_code=int(rec.expiry_code),
            verified_expiry=normalized_exp,
            verification_status=status,
            evidence_source=rec.evidence_source.strip(),
            evidence_ref=rec.evidence_ref.strip(),
        )
        key = _registry_key(
            normalized.session_ist,
            normalized.underlying,
            normalized.expiry_flag,
            normalized.expiry_code,
        )
        prev = registry.get(key)
        if prev is not None and (
            prev.verified_expiry != normalized.verified_expiry
            or prev.verification_status != normalized.verification_status
        ):
            raise UnverifiedExpiryError(f"conflicting expiry verification records for {key}")
        registry[key] = normalized
    return registry


def attach_verified_expiries(
    raw_rolling: pd.DataFrame,
    registry: Mapping[RegistryKey, ExpiryVerification],
    *,
    strict: bool = True,
) -> pd.DataFrame:
    """Join dated verified expiries onto raw rolling option rows.

    When strict=True (mandatory before reconstruction/backtesting), raises
    UnverifiedExpiryError if any row is missing, unverified, ambiguous, or
    conflicts with an existing expiry column.
    """
    out = raw_rolling.copy()
    if out.empty:
        out["expiry"] = pd.Series(dtype=object)
        out["expiry_verification_status"] = pd.Series(dtype=object)
        out["expiry_evidence_source"] = pd.Series(dtype=object)
        out["expiry_evidence_ref"] = pd.Series(dtype=object)
        return out

    required = {"ts", "underlying", "expiry_flag", "expiry_code"}
    missing_cols = required - set(out.columns)
    if missing_cols:
        raise UnverifiedExpiryError(
            f"raw_rolling missing identity columns for expiry join: {sorted(missing_cols)}"
        )

    existing_exp_col = (
        "expiry"
        if "expiry" in out.columns
        else ("expiry_date" if "expiry_date" in out.columns else None)
    )
    expiries: list[str | None] = []
    statuses: list[str] = []
    sources: list[str] = []
    refs: list[str] = []

    for idx, row in out.iterrows():
        session_ist = _ist_date_str(int(row["ts"]))
        key = _registry_key(
            session_ist,
            str(row["underlying"]),
            str(row["expiry_flag"]),
            int(row["expiry_code"]),
        )
        rec = registry.get(key)
        if rec is None:
            if strict:
                raise UnverifiedExpiryError(f"Unverified rolling series key {key}")
            expiries.append(None)
            statuses.append("UNVERIFIED")
            sources.append("")
            refs.append("")
            continue

        if rec.verification_status != "VERIFIED" or rec.verified_expiry is None:
            if strict:
                raise UnverifiedExpiryError(
                    f"Rolling series key {key} has status {rec.verification_status}"
                )
            expiries.append(None)
            statuses.append(rec.verification_status)
            sources.append(rec.evidence_source)
            refs.append(rec.evidence_ref)
            continue

        if existing_exp_col is not None:
            existing_val = row[existing_exp_col]
            if pd.notna(existing_val) and str(existing_val).strip() not in ("", rec.verified_expiry):
                raise UnverifiedExpiryError(
                    f"Existing {existing_exp_col}={existing_val!r} disagrees with verified "
                    f"expiry {rec.verified_expiry!r} for key {key} (row {idx})"
                )

        expiries.append(rec.verified_expiry)
        statuses.append("VERIFIED")
        sources.append(rec.evidence_source)
        refs.append(rec.evidence_ref)

    out["expiry"] = expiries
    out["expiry_verification_status"] = statuses
    out["expiry_evidence_source"] = sources
    out["expiry_evidence_ref"] = refs
    return out


def _validate_spot_frame(spot_1m: pd.DataFrame) -> pd.DataFrame:
    required = {"ts", "open", "high", "low", "close"}
    missing = required - set(spot_1m.columns)
    if missing:
        raise ValueError(f"spot_1m missing required columns: {sorted(missing)}")
    if spot_1m.empty:
        return spot_1m.copy()
    work = spot_1m.copy()
    work["ts"] = work["ts"].astype("int64")
    if (work["ts"] % 60 != 0).any():
        raise ValueError("spot_1m ts values must be UTC epoch minutes divisible by 60")
    if work["ts"].duplicated().any():
        raise ValueError("spot_1m contains duplicate timestamps")
    work = work.sort_values("ts", kind="mergesort").reset_index(drop=True)
    work["_ist_date"] = [_ist_date_str(int(t)) for t in work["ts"]]
    return work


def _evaluate_strategy(
    kind: str,
    session_spot: pd.DataFrame,
    *,
    step: int,
    exit_at: str,
    square_off_cutoff: str,
    entry_until: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> list:
    kw = dict(params or {})
    side_filter = str(kw.pop("side_filter", "BOTH")).upper()
    strike_offset = int(kw.pop("strike_offset", 0))
    kw.pop("step", None)
    kw.pop("exit_at", None)
    kw.pop("square_off_cutoff", None)
    kw.pop("entry_until", None)
    if entry_until is not None:
        eff_entry = entry_until
    else:
        t_ex = datetime.strptime(exit_at, "%H:%M")
        t_max = datetime.strptime("15:00", "%H:%M")
        if t_ex <= t_max:
            eff_entry = (t_ex - timedelta(minutes=1)).strftime("%H:%M")
        else:
            eff_entry = "15:00"
    defn = StrategyDefinition(
        id=f"planner_{kind}",
        version="1.0",
        kind=str(kind).strip().lower(),
        underlying="NIFTY",
        parameters=kw,
        side_filter=side_filter,  # type: ignore[arg-type]
        strike_step=int(step),
        strike_offset=strike_offset,
        entry_until=eff_entry,
        exit_at=exit_at,
        square_off_cutoff=square_off_cutoff,
    )
    return evaluate_definition(defn, session_spot)


def generate_candidate_signals(
    spot_1m: pd.DataFrame,
    *,
    strategies: Iterable[tuple[str, str] | tuple[str, str, Mapping[str, Any]]] = DEFAULT_STRATEGIES,
    step: int = 50,
    offset_pad: int = 1,
    max_offset: int = 10,
    exit_at: str = "15:05",
    square_off_cutoff: str = "15:10",
    entry_until: str | None = "15:00",
    underlying: str = "NIFTY",
    expiry_flag: str = "WEEK",
    expiry_code: int = 1,
    expiry_registry: Mapping[RegistryKey, ExpiryVerification] | None = None,
    evaluated_signals: list | None = None,
    session_grid: range | None = None,
) -> pd.DataFrame:
    """Evaluate Spot strategies causally and record fixed-strike holding offset ranges."""
    t_exit, t_cutoff = validate_cutoffs(exit_at, square_off_cutoff, session_grid=session_grid)
    t_entry_until = (
        datetime.strptime(entry_until, "%H:%M").time() if entry_until is not None else None
    )
    if offset_pad < 0 or max_offset < 0:
        raise ValueError("offset_pad and max_offset must be non-negative")

    cols = [
        "strategy",
        "session_ist",
        "underlying",
        "expiry_flag",
        "expiry_code",
        "expiry",
        "expiry_verification_status",
        "decision_ts",
        "decision_ist",
        "entry_ts",
        "entry_ist",
        "exit_signal_ts",
        "exit_signal_ist",
        "exit_fill_ts",
        "exit_fill_ist",
        "exit_reason",
        "direction",
        "side",
        "strike",
        "decision_close",
        "stop_spot",
        "target_spot",
        "window_bars",
        "min_dhan_rel_strike",
        "max_dhan_rel_strike",
        "max_abs_rel_strike",
        "padded_min_rel",
        "padded_max_rel",
        "clamped_out_of_range",
    ]
    spot = _validate_spot_frame(spot_1m)
    if spot.empty:
        return pd.DataFrame(columns=cols)

    u_norm = underlying.upper()
    flag_norm = expiry_flag.upper()
    code_norm = int(expiry_code)
    records: list[dict[str, Any]] = []

    for session_ist, day_df in spot.groupby("_ist_date", sort=True):
        session_spot = day_df.drop(columns=["_ist_date"]).reset_index(drop=True)
        reg_rec = (
            expiry_registry.get(_registry_key(session_ist, u_norm, flag_norm, code_norm))
            if expiry_registry is not None
            else None
        )
        if reg_rec is not None and reg_rec.verification_status == "VERIFIED":
            ver_expiry: str | None = reg_rec.verified_expiry
            ver_status = "VERIFIED"
        elif reg_rec is not None:
            ver_expiry = None
            ver_status = reg_rec.verification_status
        else:
            ver_expiry = None
            ver_status = "UNVERIFIED"

        for spec in strategies:
            if len(spec) == 2:
                strat_name, kind = spec
                params = None
            else:
                strat_name, kind, params = spec
            signals = evaluated_signals if evaluated_signals is not None else _evaluate_strategy(
                kind,
                session_spot,
                step=step,
                exit_at=exit_at,
                square_off_cutoff=square_off_cutoff,
                entry_until=entry_until,
                params=params,
            )
            for sig in signals:
                entry_ts = int(sig.ts) + 60
                if t_entry_until is not None and _ts_to_ist_time(entry_ts) >= t_entry_until:
                    continue
                # Require at least one observed Spot bar at or after signal bar close to evaluate exit.
                eval_rows = session_spot.loc[session_spot["ts"] >= entry_ts]
                if eval_rows.empty:
                    continue

                exit_signal_ts = int(eval_rows["ts"].iloc[-1])
                exit_reason = "session_end"
                for _, srow in eval_rows.iterrows():
                    bar_ts = int(srow["ts"])
                    bar_close_ts = bar_ts + 60
                    adverse = float(srow["low"]) if sig.direction == 1 else float(srow["high"])
                    favorable = float(srow["close"])
                    if sig.direction * (adverse - sig.stop_spot) <= 0:
                        exit_signal_ts = bar_ts
                        exit_reason = "stop"
                        break
                    if sig.direction * (favorable - sig.target_spot) >= 0:
                        exit_signal_ts = bar_ts
                        exit_reason = "target"
                        break
                    if _ts_to_ist_time(bar_close_ts) >= t_exit:
                        exit_signal_ts = bar_ts
                        exit_reason = "scheduled"
                        break

                # Never fall back to the signal candle on truncated sessions.
                exit_fill_ts: int | None = (
                    exit_signal_ts + 60 if exit_reason in ("stop", "target", "scheduled") else None
                )
                window_end_ts = exit_fill_ts if exit_fill_ts is not None else exit_signal_ts
                window_bars = ((window_end_ts - entry_ts) // 60) + 1

                window_spot = session_spot.loc[
                    (session_spot["ts"] >= entry_ts) & (session_spot["ts"] <= window_end_ts)
                ]
                offsets = [
                    dhan_offset_for_strike(sig.strike, float(close), step, sig.side)
                    for close in window_spot["close"]
                ]
                min_rel = min(offsets)
                max_rel = max(offsets)
                pad_min_raw = min_rel - offset_pad
                pad_max_raw = max_rel + offset_pad
                clamped = pad_min_raw < -max_offset or pad_max_raw > max_offset
                records.append(
                    {
                        "strategy": strat_name,
                        "session_ist": session_ist,
                        "underlying": u_norm,
                        "expiry_flag": flag_norm,
                        "expiry_code": code_norm,
                        "expiry": ver_expiry,
                        "expiry_verification_status": ver_status,
                        "decision_ts": int(sig.ts),
                        "decision_ist": _ist_hhmm(int(sig.ts)),
                        "entry_ts": entry_ts,
                        "entry_ist": _ist_hhmm(entry_ts),
                        "exit_signal_ts": exit_signal_ts,
                        "exit_signal_ist": _ist_hhmm(exit_signal_ts),
                        "exit_fill_ts": exit_fill_ts,
                        "exit_fill_ist": _ist_hhmm(exit_fill_ts) if exit_fill_ts is not None else "",
                        "exit_reason": exit_reason,
                        "direction": int(sig.direction),
                        "side": sig.side,
                        "strike": int(sig.strike),
                        "decision_close": float(sig.decision_close),
                        "stop_spot": float(sig.stop_spot),
                        "target_spot": float(sig.target_spot),
                        "window_bars": window_bars,
                        "min_dhan_rel_strike": min_rel,
                        "max_dhan_rel_strike": max_rel,
                        "max_abs_rel_strike": max(abs(min_rel), abs(max_rel)),
                        "padded_min_rel": max(-max_offset, pad_min_raw),
                        "padded_max_rel": min(max_offset, pad_max_raw),
                        "clamped_out_of_range": clamped,
                    }
                )

    return pd.DataFrame(records, columns=cols)


def build_signal_manifest(
    candidates: pd.DataFrame,
    *,
    cache_status: Mapping[tuple[str, str, str, int, int, str], str] | None = None,
    offset_pad: int = 1,
    max_offset: int = 10,
    security_id: str = NIFTY_SECURITY_ID,
) -> pd.DataFrame:
    """Deduplicate candidate holding ranges into padded 1-day rollingoption planning slots."""
    cols = [
        "session_ist",
        "underlying",
        "expiry_flag",
        "expiry_code",
        "offset",
        "side",
        "strike",
        "option_type",
        "slot_role",
        "signal_count",
        "strategies",
        "expiry",
        "expiry_verification_status",
        "endpoint",
        "security_id",
        "interval_minutes",
        "cache_state",
        "status",
    ]
    if candidates.empty:
        return pd.DataFrame(columns=cols)

    buckets: dict[tuple[str, str, str, int, int, str], dict[str, Any]] = {}
    for _, row in candidates.iterrows():
        min_core = int(row["min_dhan_rel_strike"])
        max_core = int(row["max_dhan_rel_strike"])
        lo = max(-max_offset, min_core - offset_pad)
        hi = min(max_offset, max_core + offset_pad)
        session_ist = str(row["session_ist"])
        underlying = str(row["underlying"]).upper()
        flag = str(row["expiry_flag"]).upper()
        code = int(row["expiry_code"])
        side = str(row["side"]).upper()
        strat = str(row["strategy"])
        exp = row.get("expiry")
        ver_status = str(row.get("expiry_verification_status", "UNVERIFIED"))

        for offset in range(lo, hi + 1):
            key = (session_ist, underlying, flag, code, offset, side)
            is_core = min_core <= offset <= max_core
            entry = buckets.get(key)
            if entry is None:
                buckets[key] = {
                    "role": "core" if is_core else "padding",
                    "signals": 1,
                    "strategies": {strat},
                    "expiry": exp if pd.notna(exp) else None,
                    "ver_status": ver_status,
                }
            else:
                if is_core:
                    entry["role"] = "core"
                entry["signals"] += 1
                entry["strategies"].add(strat)
                if entry["ver_status"] != "VERIFIED" or ver_status != "VERIFIED":
                    entry["ver_status"] = (
                        "AMBIGUOUS"
                        if "AMBIGUOUS" in (entry["ver_status"], ver_status)
                        else "UNVERIFIED"
                    )

    rows = []
    for key in sorted(buckets):
        session_ist, underlying, flag, code, offset, side = key
        meta = buckets[key]
        c_state = cache_status.get(key, "missing") if cache_status is not None else "unknown"
        if c_state == "review":
            status = "HOLD_REVIEW_CACHE"
        elif meta["ver_status"] != "VERIFIED":
            status = "HOLD_VERIFY_EXPIRY_AND_WINDOW"
        elif c_state == "cached":
            status = "CACHED_VERIFIED"
        else:
            status = "HOLD_VERIFY_WINDOW"
        rows.append(
            {
                "session_ist": session_ist,
                "underlying": underlying,
                "expiry_flag": flag,
                "expiry_code": code,
                "offset": offset,
                "side": side,
                "strike": format_dhan_strike(offset),
                "option_type": "CALL" if side == "CE" else "PUT",
                "slot_role": meta["role"],
                "signal_count": meta["signals"],
                "strategies": ",".join(sorted(meta["strategies"])),
                "expiry": meta["expiry"],
                "expiry_verification_status": meta["ver_status"],
                "endpoint": "rollingoption",
                "security_id": str(security_id),
                "interval_minutes": 1,
                "cache_state": c_state,
                "status": status,
            }
        )
    return pd.DataFrame(rows, columns=cols)


def _valid_raw_mask(df: pd.DataFrame) -> pd.Series:
    def _num(col: str) -> pd.Series:
        return pd.to_numeric(df[col], errors="coerce")

    o, h, l, c = _num("open"), _num("high"), _num("low"), _num("close")
    v, strike, spot = _num("volume"), _num("strike"), _num("spot")
    finite = (
        o.map(math.isfinite)
        & h.map(math.isfinite)
        & l.map(math.isfinite)
        & c.map(math.isfinite)
        & v.map(math.isfinite)
        & strike.map(math.isfinite)
        & spot.map(math.isfinite)
    )
    return (
        finite
        & (l > 0.0)
        & (l <= pd.concat([o, c], axis=1).min(axis=1))
        & (h >= pd.concat([o, c], axis=1).max(axis=1))
        & (v >= 0.0)
        & (strike > 0.0)
        & (spot > 0.0)
    )


def _split_duplicates(df: pd.DataFrame, key_cols: list[str]) -> tuple[pd.DataFrame, set[tuple]]:
    """Keep consistent duplicates (smallest |rel_strike|); isolate OHLC-conflicting keys."""
    if df.empty:
        return df.copy(), set()
    conflicts: set[tuple] = set()
    dup_mask = df.duplicated(subset=key_cols, keep=False)
    if dup_mask.any():
        for key, grp in df.loc[dup_mask].groupby(key_cols, sort=False):
            unique_ohlc = grp.loc[:, list(_OHLC_COLS)].drop_duplicates()
            if len(unique_ohlc) > 1:
                conflicts.add(key if isinstance(key, tuple) else (key,))
    work = df.copy()
    if conflicts:
        conflict_idx = [
            i
            for i, row in work.iterrows()
            if tuple(row[c] for c in key_cols) in conflicts
        ]
        work = work.drop(index=conflict_idx)
    if "rel_strike" in work.columns:
        work["_abs_rel"] = work["rel_strike"].astype(float).abs()
        work = (
            work.sort_values(key_cols + ["_abs_rel"], kind="mergesort")
            .drop_duplicates(subset=key_cols, keep="first")
            .drop(columns=["_abs_rel"])
        )
    else:
        work = work.sort_values(key_cols, kind="mergesort").drop_duplicates(
            subset=key_cols, keep="first"
        )
    return work, conflicts


def build_coverage_report(
    candidates: pd.DataFrame,
    raw_rolling: pd.DataFrame,
    spot_1m: pd.DataFrame,
    *,
    expiry_registry: Mapping[RegistryKey, ExpiryVerification] | None = None,
    check_spikes: bool = True,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Report entry, intermediate, exit_signal, and exit_fill availability per candidate."""
    rep_cols = [
        "strategy",
        "session_ist",
        "decision_ts",
        "entry_ts",
        "exit_signal_ts",
        "exit_fill_ts",
        "exit_reason",
        "strike",
        "side",
        "expiry",
        "expiry_verified",
        "required_bars",
        "spot_missing_bars",
        "spot_complete",
        "entry_available",
        "exit_signal_available",
        "exit_fill_available",
        "intermediate_expected",
        "intermediate_available",
        "intermediate_missing",
        "missing_total",
        "continuous_available",
        "duplicate_conflict_bars",
        "quarantined_bars",
        "missing_entry_ts",
        "missing_exit_fill_ts",
        "missing_intermediate_sample",
        "missing_spot_sample",
        "ready_for_backtest",
    ]
    if candidates.empty:
        empty_summary: dict[str, Any] = {
            "total_candidates": 0,
            "by_strategy": {},
            "entry_available": 0,
            "entry_and_exit_signal_available": 0,
            "entry_and_exit_fill_available": 0,
            "continuous_available": 0,
            "ready_for_backtest": 0,
            "total_missing_entry": 0,
            "total_missing_exit_fill": 0,
            "total_missing_intermediate": 0,
            "total_spot_missing_bars": 0,
            "strike_band_coverage": [
                {"offset": k, "band": f"ATM±{k}", "candidates_covered": 0, "pct": 0.0}
                for k in range(11)
            ],
        }
        return pd.DataFrame(columns=rep_cols), empty_summary

    spot = _validate_spot_frame(spot_1m)
    spot_ts_set: set[int] = set(spot["ts"].astype(int).tolist()) if not spot.empty else set()
    reg = expiry_registry if expiry_registry is not None else {}

    usable_by_contract: dict[tuple[str, str, str, int, float, str], set[int]] = {}
    conflicts_by_contract: dict[tuple[str, str, str, int, float, str], set[int]] = {}
    quarantined_by_contract: dict[tuple[str, str, str, int, float, str], set[int]] = {}

    if not raw_rolling.empty:
        # Consistently validate dated expiry columns against registry (raises on mismatch).
        raw = attach_verified_expiries(raw_rolling, reg, strict=False)
        raw["ts"] = raw["ts"].astype("int64")
        raw["underlying"] = raw["underlying"].astype(str).str.upper()
        raw["expiry_flag"] = raw["expiry_flag"].astype(str).str.upper()
        raw["expiry_code"] = raw["expiry_code"].astype(int)
        raw["opt_type"] = raw["opt_type"].astype(str).str.upper()
        raw["strike"] = raw["strike"].astype(float)
        raw["_session_ist"] = [_ist_date_str(int(t)) for t in raw["ts"]]
        valid_raw = raw.loc[_valid_raw_mask(raw) & (pd.to_numeric(raw["volume"], errors="coerce") > 0)].copy()
        key_cols = ["_session_ist", "underlying", "expiry_flag", "expiry_code", "strike", "opt_type", "ts"]
        deduped, conflict_keys = _split_duplicates(valid_raw, key_cols)

        for ck in conflict_keys:
            sess, und, flag, code, strike, side, ts = ck
            conflicts_by_contract.setdefault((sess, und, flag, int(code), float(strike), side), set()).add(int(ts))

        if check_spikes and not deduped.empty:
            for ckey, grp in deduped.groupby(
                ["_session_ist", "underlying", "expiry_flag", "expiry_code", "strike", "opt_type"],
                sort=False,
            ):
                sess, und, flag, code, strike, side = ckey
                norm_key = (sess, und, flag, int(code), float(strike), side)
                in_spot = grp.loc[grp["ts"].isin(spot_ts_set)]
                no_spot = grp.loc[~grp["ts"].isin(spot_ts_set)]
                q_set: set[int] = set()
                ok_ts: set[int] = set(no_spot["ts"].astype(int).tolist())
                if not in_spot.empty:
                    checked = quarantine_spikes(in_spot, spot)
                    q_set = set(checked.loc[checked["quarantined"], "ts"].astype(int).tolist())
                    ok_ts.update(checked.loc[~checked["quarantined"], "ts"].astype(int).tolist())
                usable_by_contract[norm_key] = ok_ts
                if q_set:
                    quarantined_by_contract[norm_key] = q_set
        else:
            for ckey, grp in deduped.groupby(
                ["_session_ist", "underlying", "expiry_flag", "expiry_code", "strike", "opt_type"],
                sort=False,
            ):
                sess, und, flag, code, strike, side = ckey
                usable_by_contract[(sess, und, flag, int(code), float(strike), side)] = set(
                    grp["ts"].astype(int).tolist()
                )

    rows: list[dict[str, Any]] = []
    for _, cand in candidates.iterrows():
        sess = str(cand["session_ist"])
        und = str(cand["underlying"]).upper()
        flag = str(cand["expiry_flag"]).upper()
        code = int(cand["expiry_code"])
        strike = float(cand["strike"])
        side = str(cand["side"]).upper()
        entry_ts = int(cand["entry_ts"])
        exit_sig_ts = int(cand["exit_signal_ts"])
        raw_fill = cand.get("exit_fill_ts")
        exit_fill_ts: int | None = int(raw_fill) if pd.notna(raw_fill) else None

        reg_rec = reg.get(_registry_key(sess, und, flag, code)) if expiry_registry is not None else None
        expiry_verified = bool(
            reg_rec is not None
            and reg_rec.verification_status == "VERIFIED"
            and reg_rec.verified_expiry is not None
        )
        verified_expiry = reg_rec.verified_expiry if expiry_verified and reg_rec is not None else None
        cand_exp = cand.get("expiry")
        if expiry_verified and pd.notna(cand_exp) and str(cand_exp).strip() not in ("", verified_expiry):
            raise UnverifiedExpiryError(
                f"Candidate expiry {cand_exp!r} disagrees with verified expiry {verified_expiry!r} on {sess}"
            )

        # Build the expected 1-minute grid independently of available Spot/option bars.
        window_end_ts = exit_fill_ts if exit_fill_ts is not None else exit_sig_ts
        window_ts = list(range(entry_ts, window_end_ts + 60, 60)) if window_end_ts >= entry_ts else []
        intermediate_ts = (
            [t for t in window_ts if entry_ts < t < exit_fill_ts]
            if exit_fill_ts is not None
            else [t for t in window_ts if t > entry_ts]
        )

        spot_missing_list = [t for t in window_ts if t not in spot_ts_set]
        spot_complete = bool(window_ts) and not spot_missing_list

        ckey = (sess, und, flag, code, strike, side)
        usable_ts = usable_by_contract.get(ckey, set())
        conflict_ts = conflicts_by_contract.get(ckey, set()) & set(window_ts)
        q_ts = quarantined_by_contract.get(ckey, set()) & set(window_ts)

        entry_ok = entry_ts in usable_ts
        exit_sig_ok = exit_sig_ts in usable_ts
        exit_fill_ok = (exit_fill_ts is not None) and (exit_fill_ts in usable_ts)
        inter_avail = sum(1 for t in intermediate_ts if t in usable_ts)
        inter_missing_list = [t for t in intermediate_ts if t not in usable_ts]
        missing_total = sum(1 for t in window_ts if t not in usable_ts)
        continuous_ok = (missing_total == 0) and (exit_fill_ts is not None) and bool(window_ts)
        ready = continuous_ok and spot_complete and expiry_verified and len(conflict_ts) == 0

        rows.append(
            {
                "strategy": cand["strategy"],
                "session_ist": sess,
                "decision_ts": int(cand["decision_ts"]),
                "entry_ts": entry_ts,
                "exit_signal_ts": exit_sig_ts,
                "exit_fill_ts": exit_fill_ts,
                "exit_reason": cand["exit_reason"],
                "strike": int(strike),
                "side": side,
                "expiry": verified_expiry,
                "expiry_verified": expiry_verified,
                "required_bars": len(window_ts),
                "spot_missing_bars": len(spot_missing_list),
                "spot_complete": spot_complete,
                "entry_available": entry_ok,
                "exit_signal_available": exit_sig_ok,
                "exit_fill_available": exit_fill_ok,
                "intermediate_expected": len(intermediate_ts),
                "intermediate_available": inter_avail,
                "intermediate_missing": len(inter_missing_list),
                "missing_total": missing_total,
                "continuous_available": continuous_ok,
                "duplicate_conflict_bars": len(conflict_ts),
                "quarantined_bars": len(q_ts),
                "missing_entry_ts": "" if entry_ok else _ist_hhmm(entry_ts),
                "missing_exit_fill_ts": (
                    "UNAVAILABLE"
                    if exit_fill_ts is None
                    else ("" if exit_fill_ok else _ist_hhmm(exit_fill_ts))
                ),
                "missing_intermediate_sample": ",".join(
                    _ist_hhmm(t) for t in inter_missing_list[:10]
                ),
                "missing_spot_sample": ",".join(_ist_hhmm(t) for t in spot_missing_list[:10]),
                "ready_for_backtest": ready,
            }
        )

    rep = pd.DataFrame(rows, columns=rep_cols)
    total = len(rep)
    by_strat = {
        str(name): {
            "candidates": int(len(g)),
            "entry_available": int(g["entry_available"].sum()),
            "entry_and_exit_fill_available": int((g["entry_available"] & g["exit_fill_available"]).sum()),
            "continuous_available": int(g["continuous_available"].sum()),
            "ready_for_backtest": int(g["ready_for_backtest"].sum()),
        }
        for name, g in rep.groupby("strategy", sort=True)
    }
    max_abs = candidates["max_abs_rel_strike"].astype(int)
    band_coverage = [
        {
            "offset": k,
            "band": f"ATM±{k}",
            "candidates_covered": int((max_abs <= k).sum()),
            "pct": round(float((max_abs <= k).sum()) / total * 100.0, 1) if total else 0.0,
        }
        for k in range(11)
    ]
    summary: dict[str, Any] = {
        "total_candidates": total,
        "by_strategy": by_strat,
        "entry_available": int(rep["entry_available"].sum()),
        "entry_and_exit_signal_available": int(
            (rep["entry_available"] & rep["exit_signal_available"]).sum()
        ),
        "entry_and_exit_fill_available": int(
            (rep["entry_available"] & rep["exit_fill_available"]).sum()
        ),
        "continuous_available": int(rep["continuous_available"].sum()),
        "ready_for_backtest": int(rep["ready_for_backtest"].sum()),
        "total_missing_entry": int((~rep["entry_available"]).sum()),
        "total_missing_exit_fill": int((~rep["exit_fill_available"]).sum()),
        "total_missing_intermediate": int(rep["intermediate_missing"].sum()),
        "total_spot_missing_bars": int(rep["spot_missing_bars"].sum()),
        "strike_band_coverage": band_coverage,
    }
    return rep, summary


def reconstruct_verified_contracts(
    raw_rolling: pd.DataFrame,
    spot_1m: pd.DataFrame,
    expiry_registry: Mapping[RegistryKey, ExpiryVerification],
    contracts: Iterable[tuple[str, float | int, str]] | pd.DataFrame | None = None,
    *,
    underlying: str = "NIFTY",
    strict_conflicts: bool = True,
) -> ReconstructionResult:
    """Reconstruct dated option contracts using `rebuild_contract`, REAL bars only.

    Always enforces strict expiry verification before calling `rebuild_contract`.
    Synthetic `B76_SYNTH` fills and quarantined spikes are excluded and counted.
    """
    verified = attach_verified_expiries(raw_rolling, expiry_registry, strict=True)
    spot = _validate_spot_frame(spot_1m)
    if verified.empty or spot.empty:
        return ReconstructionResult(
            combined=pd.DataFrame(columns=_REBUILD_COLS),
            by_symbol={},
            audit={
                "input_rows": int(len(raw_rolling)),
                "contracts_requested": 0,
                "contracts_reconstructed": 0,
                "contracts_empty": 0,
                "input_real_rows": 0,
                "quarantined_spike_rows": 0,
                "synthetic_rows_excluded": 0,
                "skipped_no_spot_rows": int(len(verified)) if spot.empty else 0,
                "output_real_rows": 0,
            },
            quarantined_rows=pd.DataFrame(),
        )

    u_norm = underlying.upper()
    work = verified.loc[verified["underlying"].astype(str).str.upper() == u_norm].copy()
    work["ts"] = work["ts"].astype("int64")
    work["opt_type"] = work["opt_type"].astype(str).str.upper()
    work["strike"] = work["strike"].astype(float)
    work["_session_ist"] = [_ist_date_str(int(t)) for t in work["ts"]]
    work = work.loc[_valid_raw_mask(work)].copy()

    dedup_key = ["ts", "underlying", "expiry", "strike", "opt_type"]
    deduped, conflict_keys = _split_duplicates(work, dedup_key)
    if conflict_keys and strict_conflicts:
        sample = sorted(conflict_keys)[:3]
        raise ValueError(f"Conflicting duplicate OHLC rows detected for dated contracts: {sample}")

    spot_by_day: dict[str, pd.DataFrame] = {
        day: grp.drop(columns=["_ist_date"]).reset_index(drop=True)
        for day, grp in spot.groupby("_ist_date", sort=True)
    }

    if contracts is None:
        targets = sorted(
            {
                (str(r["expiry"]), float(r["strike"]), str(r["opt_type"]))
                for _, r in deduped.iterrows()
            }
        )
    elif isinstance(contracts, pd.DataFrame):
        side_col = "opt_type" if "opt_type" in contracts.columns else "side"
        targets = sorted(
            {
                (str(r["expiry"]), float(r["strike"]), str(r[side_col]).upper())
                for _, r in contracts.iterrows()
                if pd.notna(r.get("expiry"))
            }
        )
    else:
        targets = sorted({(str(e), float(s), str(o).upper()) for e, s, o in contracts})

    combined_parts: list[pd.DataFrame] = []
    by_symbol: dict[str, pd.DataFrame] = {}
    quarantined_parts: list[pd.DataFrame] = []
    input_real_rows = 0
    synthetic_excluded = 0
    skipped_no_spot = 0
    contracts_reconstructed = 0
    contracts_empty = 0

    for expiry_iso, strike, opt_type in targets:
        slice_df = deduped.loc[
            (deduped["expiry"] == expiry_iso)
            & (deduped["strike"] == strike)
            & (deduped["opt_type"] == opt_type)
        ]
        if slice_df.empty:
            contracts_empty += 1
            continue

        real_parts: list[pd.DataFrame] = []
        exp_date = date.fromisoformat(expiry_iso)
        for sess, day_raw in slice_df.groupby("_session_ist", sort=True):
            session_spot = spot_by_day.get(sess)
            if session_spot is None or session_spot.empty:
                skipped_no_spot += int(len(day_raw))
                continue
            spot_ts_set = set(session_spot["ts"].astype(int).tolist())
            in_spot = day_raw.loc[day_raw["ts"].isin(spot_ts_set)]
            skipped_no_spot += int(len(day_raw) - len(in_spot))
            if in_spot.empty:
                continue
            input_real_rows += int(len(in_spot))

            rebuilt = rebuild_contract(
                day_raw,
                session_spot,
                exp_date,
                strike,
                opt_type,
                underlying=u_norm,
            )
            if rebuilt.empty:
                quarantined_parts.append(in_spot.copy())
                continue
            is_real = (rebuilt["fill_source"] == "REAL") & (~rebuilt["estimated"].astype(bool))
            synthetic_excluded += int((~is_real).sum())
            real_only = rebuilt.loc[is_real].copy()
            real_ts_set = set(real_only["ts"].astype(int).tolist())
            dropped_q = in_spot.loc[~in_spot["ts"].isin(real_ts_set)]
            if not dropped_q.empty:
                quarantined_parts.append(dropped_q.copy())
            if not real_only.empty:
                real_parts.append(real_only)

        if not real_parts:
            contracts_empty += 1
            continue
        contract_df = pd.concat(real_parts, ignore_index=True).sort_values("ts", kind="mergesort")
        combined_parts.append(contract_df)
        symbol = format_option_symbol(u_norm, exp_date, strike, opt_type)
        idx = pd.to_datetime(contract_df["ts"].astype("int64"), unit="s", utc=True).dt.tz_convert(
            "Asia/Kolkata"
        )
        sym_frame = contract_df.drop(columns=["ts", "underlying"]).copy()
        sym_frame.index = idx
        sym_frame.index.name = "ts"
        by_symbol[symbol] = sym_frame
        contracts_reconstructed += 1

    combined = (
        pd.concat(combined_parts, ignore_index=True)
        .sort_values(["ts", "underlying", "expiry", "strike", "opt_type"], kind="mergesort")
        .reset_index(drop=True)
        if combined_parts
        else pd.DataFrame(columns=_REBUILD_COLS)
    )
    quarantined_rows = (
        pd.concat(quarantined_parts, ignore_index=True) if quarantined_parts else pd.DataFrame()
    )
    audit = {
        "input_rows": int(len(raw_rolling)),
        "contracts_requested": len(targets),
        "contracts_reconstructed": contracts_reconstructed,
        "contracts_empty": contracts_empty,
        "input_real_rows": input_real_rows,
        "quarantined_spike_rows": int(len(quarantined_rows)),
        "synthetic_rows_excluded": synthetic_excluded,
        "skipped_no_spot_rows": skipped_no_spot,
        "output_real_rows": int(len(combined)),
    }
    return ReconstructionResult(
        combined=combined,
        by_symbol=by_symbol,
        audit=audit,
        quarantined_rows=quarantined_rows,
    )


def compare_download_estimates(
    manifest_slots: pd.DataFrame,
    *,
    session_count: int,
    spot_cached_sessions: int,
    spot_measured_sessions: int,
    cached_option_slots_by_band: Mapping[str, int] | None = None,
    option_minutes_per_session: int = 375,
    clock_missing_sessions: int | None = None,
    offset_pad: int = 1,
) -> pd.DataFrame:
    """Compare conservative 1-day-per-request estimates: signal-driven vs ATM ±4, ±5, ±10."""
    if session_count < 1 or spot_measured_sessions < 0:
        raise ValueError("session_count must be >= 1 and spot_measured_sessions >= 0")

    cached = dict(cached_option_slots_by_band or {})
    spot_missing = max(0, session_count - spot_cached_sessions)
    clock_status = (
        "RESOLVED"
        if (clock_missing_sessions is not None and clock_missing_sessions == 0)
        else "UNRESOLVED_SOURCE"
    )
    atm10_gross = session_count * (2 * (2 * 10 + 1))

    rows: list[dict[str, Any]] = []
    basis = (
        "EXACT_ALL_SESSIONS"
        if spot_measured_sessions >= session_count
        else f"PROJECTED_FROM_{spot_measured_sessions}_SESSIONS"
    )

    for mode, subset, note in (
        (
            "signal_driven_exact",
            manifest_slots.loc[manifest_slots["slot_role"] == "core"]
            if not manifest_slots.empty
            else manifest_slots,
            "No padding; lower bound before Dhan ATM rounding drift",
        ),
        (
            "signal_driven_padded",
            manifest_slots,
            f"Includes ±{offset_pad} padding; Stage 2 after Spot-first signals",
        ),
    ):
        measured_total = int(len(subset))
        measured_cached = int(cached.get(mode, 0))
        avg_per_day = (measured_total / spot_measured_sessions) if spot_measured_sessions else 0.0
        projected_gross = (
            measured_total
            if spot_measured_sessions >= session_count
            else math.ceil(avg_per_day * session_count)
        )
        missing_est = max(0, projected_gross - measured_cached)
        rows.append(
            {
                "mode": mode,
                "estimate_basis": basis,
                "series_per_day": round(avg_per_day, 2),
                "sessions_in_month": session_count,
                "spot_measured_sessions": spot_measured_sessions,
                "measured_series_days": measured_total,
                "total_series_days_gross": projected_gross,
                "cached_series_days": measured_cached,
                "missing_requests_1day": missing_est,
                "spot_missing_requests_1day": spot_missing,
                "clock_status": clock_status,
                "max_option_rows": projected_gross * option_minutes_per_session,
                "pct_vs_atm10": round(projected_gross / atm10_gross * 100.0, 1),
                "notes": note,
            }
        )

    for k, note in (
        (4, "Step 1 sample covered 55/55 within ±4 (unverified across full month)"),
        (5, "Matches existing downloader.stage1_strike_offsets minimum floor"),
        (10, "Matches existing march-dry-run.csv full Dhan rolling range"),
    ):
        mode = f"fixed_atm_{k}"
        per_day = 2 * (2 * k + 1)
        gross = session_count * per_day
        band_cached = int(cached.get(mode, 0))
        rows.append(
            {
                "mode": mode,
                "estimate_basis": "EXACT_FIXED_BAND",
                "series_per_day": float(per_day),
                "sessions_in_month": session_count,
                "spot_measured_sessions": spot_measured_sessions,
                "measured_series_days": gross,
                "total_series_days_gross": gross,
                "cached_series_days": band_cached,
                "missing_requests_1day": max(0, gross - band_cached),
                "spot_missing_requests_1day": spot_missing,
                "clock_status": clock_status,
                "max_option_rows": gross * option_minutes_per_session,
                "pct_vs_atm10": round(gross / atm10_gross * 100.0, 1),
                "notes": note,
            }
        )

    return pd.DataFrame(rows)


def _normalize_extra_columns(
    extra_columns: Iterable[str],
    reserved: Iterable[str],
) -> tuple[str, ...]:
    extra = tuple(str(col) for col in extra_columns)
    if len(set(extra)) != len(extra):
        raise ValueError(f"Duplicate extra_columns requested: {extra}")
    overlap = sorted(set(extra) & set(reserved))
    if overlap:
        raise ValueError(f"extra_columns overlap with reserved columns: {overlap}")
    return extra


def filter_observed_options(
    raw_rolling: pd.DataFrame,
    spot: pd.DataFrame,
    *,
    expiry_registry: Mapping[RegistryKey, ExpiryVerification],
    strict: bool = True,
    extra_columns: Iterable[str] = (),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Filter raw rolling rows directly to verified non-quarantined REAL bars (no Black-76 synthesis)."""
    extra = _normalize_extra_columns(extra_columns, _REBUILD_COLS)
    out_cols = _REBUILD_COLS + list(extra)
    if raw_rolling.empty or spot.empty:
        return pd.DataFrame(columns=out_cols), pd.DataFrame()
    missing_extra = [col for col in extra if col not in raw_rolling.columns]
    if missing_extra:
        raise ValueError(f"raw_rolling missing requested extra_columns: {missing_extra}")

    attached = attach_verified_expiries(raw_rolling, expiry_registry, strict=strict)
    if strict and attached["expiry"].isna().any():
        raise UnverifiedExpiryError("Verified expiry missing on one or more rolling option rows")

    if not _valid_raw_mask(attached).all():
        raise ValueError("Invalid observed option OHLC or volume")
    keys = ["underlying", "expiry", "strike", "opt_type", "ts"]
    work = attached.copy()
    work["underlying"] = work["underlying"].astype(str).str.strip().str.upper()
    work["opt_type"] = (
        work["opt_type"]
        .astype(str)
        .str.strip()
        .str.upper()
        .replace({"CALL": "CE", "PUT": "PE"})
    )
    work["strike"] = work["strike"].astype(float)
    work["expiry"] = work["expiry"].astype(str)
    work["ts"] = work["ts"].astype("int64")
    if work.drop_duplicates(keys + list(_OHLC_COLS)).duplicated(keys).any():
        raise ValueError("Conflicting duplicate OHLC rows")

    if "rel_strike" in work.columns:
        work["_abs_rel"] = work["rel_strike"].astype(float).abs()
        work = work.sort_values(
            ["underlying", "expiry", "strike", "opt_type", "ts", "_abs_rel"],
            kind="mergesort",
        ).drop_duplicates(subset=["underlying", "expiry", "strike", "opt_type", "ts"], keep="first")
        work = work.drop(columns=["_abs_rel"])
    else:
        work = work.sort_values(
            ["underlying", "expiry", "strike", "opt_type", "ts"],
            kind="mergesort",
        ).drop_duplicates(subset=["underlying", "expiry", "strike", "opt_type", "ts"], keep="first")

    spot_ts_set = set(spot["ts"].astype("int64").tolist())
    work = work.loc[work["ts"].isin(spot_ts_set)].copy()
    if work.empty:
        return pd.DataFrame(columns=out_cols), pd.DataFrame()

    kept_parts: list[pd.DataFrame] = []
    quarantined_parts: list[pd.DataFrame] = []
    for _, grp in work.groupby(["underlying", "expiry", "strike", "opt_type"], sort=True):
        checked = quarantine_spikes(grp, spot)
        q_mask = checked["quarantined"].to_numpy(dtype=bool)
        if q_mask.any():
            quarantined_parts.append(checked.loc[q_mask].copy())
        clean = checked.loc[~q_mask].copy()
        if not clean.empty:
            clean["open"] = clean["open"].astype(float)
            clean["high"] = clean["high"].astype(float)
            clean["low"] = clean["low"].astype(float)
            clean["close"] = clean["close"].astype(float).clip(lower=0.05)
            clean["volume"] = clean["volume"].astype(float)
            clean["fill_source"] = "REAL"
            clean["estimated"] = False
            kept_parts.append(clean[out_cols])

    combined = (
        pd.concat(kept_parts, ignore_index=True)
        .sort_values(["ts", "underlying", "expiry", "strike", "opt_type"], kind="mergesort")
        .reset_index(drop=True)
        if kept_parts
        else pd.DataFrame(columns=out_cols)
    )
    quarantined = (
        pd.concat(quarantined_parts, ignore_index=True)
        if quarantined_parts
        else pd.DataFrame()
    )
    return combined, quarantined


# --- Task 4: Contract terms validation, verified view, and read-only prepare ---

TermsKey = tuple[str, str, str, Decimal, str]


@dataclass(frozen=True)
class ContractTerms:
    """Dated contract listing terms with attributable evidence."""

    session_ist: str
    underlying: str
    expiry: str
    strike: Decimal
    opt_type: str
    lot_size: int
    tick_size: Decimal
    strike_step: int
    evidence_ref: str


def _terms_key(
    session_ist: str,
    underlying: str,
    expiry: str,
    strike: Decimal | float | str,
    opt_type: str,
) -> TermsKey:
    s_dec = strike if isinstance(strike, Decimal) else Decimal(str(strike))
    return (
        str(session_ist).strip(),
        str(underlying).strip().upper(),
        str(expiry).strip(),
        s_dec.normalize(),
        str(opt_type).strip().upper(),
    )


def load_contract_terms(
    source: Iterable[ContractTerms | Mapping[str, Any]] | pd.DataFrame | Path | str,
) -> dict[TermsKey, ContractTerms]:
    """Validate and index dated contract terms CSV (fail-closed)."""
    if isinstance(source, (str, Path)):
        df = pd.read_csv(source, dtype=str, keep_default_na=False)
        items: list[ContractTerms | Mapping[str, Any]] = df.to_dict(orient="records")
    elif isinstance(source, pd.DataFrame):
        items = source.to_dict(orient="records")
    else:
        items = list(source)

    required_fields = (
        "session_ist",
        "underlying",
        "expiry",
        "strike",
        "opt_type",
        "lot_size",
        "tick_size",
        "strike_step",
        "evidence_ref",
    )
    table: dict[TermsKey, ContractTerms] = {}
    for item in items:
        if isinstance(item, ContractTerms):
            rec = item
        else:
            missing = [f for f in required_fields if f not in item]
            if missing:
                raise UnverifiedExpiryError(f"contract_terms missing required column(s): {missing}")
            try:
                strike_dec = Decimal(str(item["strike"]).strip())
                tick_dec = Decimal(str(item["tick_size"]).strip())
                lot_raw = str(item["lot_size"]).strip()
                step_raw = str(item["strike_step"]).strip()
                if not lot_raw.isdigit() or not step_raw.isdigit():
                    raise ValueError("lot_size and strike_step must be positive integers")
                lot_int = int(lot_raw)
                step_int = int(step_raw)
            except Exception as exc:
                raise UnverifiedExpiryError(f"Invalid numeric field in contract_terms: {item!r}") from exc
            rec = ContractTerms(
                session_ist=str(item["session_ist"]).strip(),
                underlying=str(item["underlying"]).strip().upper(),
                expiry=str(item["expiry"]).strip(),
                strike=strike_dec,
                opt_type=str(item["opt_type"]).strip().upper(),
                lot_size=lot_int,
                tick_size=tick_dec,
                strike_step=step_int,
                evidence_ref=str(item["evidence_ref"]).strip(),
            )

        sess_dt = _check_iso_date(rec.session_ist, "session_ist")
        exp_dt = _check_iso_date(rec.expiry, "expiry")
        if exp_dt < sess_dt:
            raise UnverifiedExpiryError(f"Contract expiry {exp_dt} precedes session {sess_dt}")
        if not rec.underlying:
            raise UnverifiedExpiryError("Contract underlying must be non-empty")
        if rec.opt_type not in ("CE", "PE"):
            raise UnverifiedExpiryError(f"Invalid opt_type {rec.opt_type!r} in contract_terms")
        if not rec.strike.is_finite() or rec.strike <= 0:
            raise UnverifiedExpiryError(f"Invalid strike {rec.strike!r} in contract_terms")
        if isinstance(rec.lot_size, bool) or not isinstance(rec.lot_size, int) or rec.lot_size <= 0:
            raise UnverifiedExpiryError(f"Invalid lot_size {rec.lot_size!r} in contract_terms")
        if not rec.tick_size.is_finite() or rec.tick_size <= 0:
            raise UnverifiedExpiryError(f"Invalid tick_size {rec.tick_size!r} in contract_terms")
        if isinstance(rec.strike_step, bool) or not isinstance(rec.strike_step, int) or rec.strike_step <= 0:
            raise UnverifiedExpiryError(f"Invalid strike_step {rec.strike_step!r} in contract_terms")
        if not rec.evidence_ref or rec.evidence_ref.lower() in DISALLOWED_EVIDENCE:
            raise UnverifiedExpiryError(f"Missing or disallowed evidence_ref in contract_terms for {rec.session_ist}")

        key = _terms_key(sess_dt.isoformat(), rec.underlying, exp_dt.isoformat(), rec.strike, rec.opt_type)
        if key in table:
            raise UnverifiedExpiryError(f"Duplicate contract_terms key {key}")
        table[key] = ContractTerms(
            session_ist=sess_dt.isoformat(),
            underlying=rec.underlying,
            expiry=exp_dt.isoformat(),
            strike=rec.strike,
            opt_type=rec.opt_type,
            lot_size=rec.lot_size,
            tick_size=rec.tick_size,
            strike_step=rec.strike_step,
            evidence_ref=rec.evidence_ref,
        )
    return table


def build_verified_option_view(
    raw_rolling: pd.DataFrame,
    spot_1m: pd.DataFrame,
    *,
    expiry_registry: Mapping[RegistryKey, ExpiryVerification],
    contract_terms: Mapping[TermsKey, ContractTerms] | None = None,
    strict: bool = True,
    extra_columns: Iterable[str] = (),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build unique (underlying, expiry, strike, opt_type, ts) observed REAL option view with terms.

    Preserves distinct expiries and underlyings at identical strike/ts, rejects
    conflicting OHLC observations, zero-volume bars, and missing terms when strict=True.
    """
    base_cols = _REBUILD_COLS + ["lot_size", "tick_size", "strike_step", "terms_evidence_ref"]
    extra = _normalize_extra_columns(extra_columns, base_cols)
    view_cols = base_cols + list(extra)
    if raw_rolling.empty or spot_1m.empty:
        return pd.DataFrame(columns=view_cols), pd.DataFrame()
    missing_extra = [col for col in extra if col not in raw_rolling.columns]
    if missing_extra:
        raise ValueError(f"raw_rolling missing requested extra_columns: {missing_extra}")

    # Check raw volume > 0 for observed verified bars (never fill on zero volume).
    work_in = raw_rolling.copy()
    if "opt_type" in work_in.columns:
        work_in["opt_type"] = (
            work_in["opt_type"]
            .astype(str)
            .str.strip()
            .str.upper()
            .replace({"CALL": "CE", "PUT": "PE"})
        )
    zero_vol_mask = pd.to_numeric(work_in["volume"], errors="coerce").fillna(0.0) <= 0.0
    if zero_vol_mask.any():
        dropped_zv = work_in.loc[zero_vol_mask].copy()
        work_in = work_in.loc[~zero_vol_mask].copy()
    else:
        dropped_zv = pd.DataFrame()

    if work_in.empty:
        return pd.DataFrame(columns=view_cols), dropped_zv

    clean, quarantined = filter_observed_options(
        work_in,
        spot_1m,
        expiry_registry=expiry_registry,
        strict=strict,
        extra_columns=extra,
    )
    if clean.empty:
        q_all = pd.concat([dropped_zv, quarantined], ignore_index=True) if not dropped_zv.empty else quarantined
        return pd.DataFrame(columns=view_cols), q_all

    if contract_terms is None:
        if strict:
            raise UnverifiedExpiryError("contract_terms required when strict=True")
        clean["lot_size"] = None
        clean["tick_size"] = None
        clean["strike_step"] = None
        clean["terms_evidence_ref"] = ""
    else:
        lots: list[int | None] = []
        ticks: list[float | None] = []
        steps: list[int | None] = []
        refs: list[str] = []
        missing_rows: list[int] = []
        for idx, row in clean.iterrows():
            sess = _ist_date_str(int(row["ts"]))
            tk = _terms_key(sess, str(row["underlying"]), str(row["expiry"]), row["strike"], str(row["opt_type"]))
            rec = contract_terms.get(tk)
            if rec is None:
                if strict:
                    raise UnverifiedExpiryError(f"Missing contract_terms for {tk}")
                missing_rows.append(idx)
                lots.append(None)
                ticks.append(None)
                steps.append(None)
                refs.append("")
            else:
                lots.append(rec.lot_size)
                ticks.append(float(rec.tick_size))
                steps.append(rec.strike_step)
                refs.append(rec.evidence_ref)
        clean["lot_size"] = lots
        clean["tick_size"] = ticks
        clean["strike_step"] = steps
        clean["terms_evidence_ref"] = refs

    # Enforce uniqueness of (underlying, expiry, strike, opt_type, ts).
    key_cols = ["underlying", "expiry", "strike", "opt_type", "ts"]
    if clean.duplicated(subset=key_cols).any():
        raise ValueError("Verified option view produced duplicate contract-timestamp keys")
    clean = clean.sort_values(["ts", "underlying", "expiry", "strike", "opt_type"], kind="mergesort").reset_index(drop=True)
    q_all = (
        pd.concat([dropped_zv, quarantined], ignore_index=True)
        if not dropped_zv.empty and not quarantined.empty
        else (dropped_zv if not dropped_zv.empty else quarantined)
    )
    return clean[view_cols], q_all


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_sessions(
    start: date, end: date, *, excluded: list | None = None, research: bool | None = None,
) -> dict[str, range]:
    from prism.core.reference import calendar

    import os
    from prism.core.research_calendar import regular_grid, special_grid, special_policy

    policy = special_policy()
    skip_special = research if research is not None else os.getenv("PRISM_RESEARCH_EXCLUDE_SPECIAL") == "1"
    cal = calendar.default_calendar()
    result = {}
    day = start
    while day <= end:
        nse = cal.session("NSE", day)
        nfo = cal.session("NFO", day)
        grid = regular_grid(day, nse, nfo)
        problem = None
        if grid is not None:
            result[day.isoformat()] = grid
        elif nse != nfo:
            problem = "Different NSE/NFO schedules"
        elif nfo:
            problem = "Nonstandard session hours"
        if day.isoformat() in policy:
            if not problem:
                raise ValueError(f"Special session override requires nonstandard hours on {day}")
            result[day.isoformat()] = special_grid(cal, day, policy[day.isoformat()])
        elif problem:
            if not skip_special:
                raise ValueError(f"{problem} on {day}")
            if excluded is not None:
                excluded.append({"session": day.isoformat(), "reason": problem})
        day += timedelta(days=1)
    return result


def session_contracts(registry, terms, sessions):
    """Resolve only verified near series, never substitute a later expiry for missing terms."""
    steps = {}
    for term in (terms or {}).values():
        if term.underlying == "NIFTY":
            steps.setdefault((term.session_ist, term.expiry), set()).add(term.strike_step)
    selected = {}
    for day in sessions:
        near = [registry[key] for flag in ("WEEK", "MONTH")
                if (key := (day, "NIFTY", flag, 1)) in registry]
        if not near or any(r.verification_status != "VERIFIED" for r in near):
            continue
        rec = min(near, key=lambda r: r.verified_expiry)
        values = steps.get((day, rec.verified_expiry), set())
        if len(values) == 1:
            selected[day] = (rec.verified_expiry, next(iter(values)), rec.expiry_flag)
    return selected


def prepare_dataset(
    *,
    database: Path | str,
    start_date: str,
    end_date: str,
    config_path: Path | str,
    out_dir: Path | str,
    expiry_registry_path: Path | str | None = None,
    contract_terms_path: Path | str | None = None,
    plugin_evidence: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Read-only `data prepare`: emit manifest, coverage, and missing-window diagnostics.

    Never writes to DuckDB, never calls network APIs, and refuses an existing output dir.
    Returns (exit_code, manifest_dict). Exit 0 when verified evidence is complete;
    exit 1 when diagnostics-only or evidence is incomplete.
    """
    import json
    import duckdb
    from prism.core.registry import load_strategy_registry, strategy_fingerprint

    out = Path(out_dir)
    if out.exists():
        raise FileExistsError(f"Output directory already exists: {out}")

    start_dt = date.fromisoformat(str(start_date))
    end_dt = date.fromisoformat(str(end_date))
    if start_dt > end_dt:
        raise ValueError(f"start_date {start_date} must be <= end_date {end_date}")

    db_path = Path(database)
    if not db_path.is_file():
        raise FileNotFoundError(f"Market database not found: {db_path}")

    cfg = load_strategy_registry(config_path)
    reg = load_expiry_registry(expiry_registry_path) if expiry_registry_path else {}
    terms = load_contract_terms(contract_terms_path) if contract_terms_path else None

    from dataclasses import replace
    from prism.core.context import build_session_context
    from prism.core.registry import resolve_rule
    from prism.core.research_calendar import session_overrides, special_policy

    excluded_sessions = []
    sessions = expected_sessions(start_dt, end_dt, excluded=excluded_sessions)
    if not sessions:
        raise ValueError('No trading sessions in requested range')
    contracts = session_contracts(reg, terms, sessions)
    issues = {}
    spot_rows = raw_rows = terms_missing_rows = cached = missing = 0
    raw_gap_series = raw_gap_checked = raw_gap_minutes = 0
    raw_gap_examples: list[dict[str, Any]] = []
    seen = set()
    cov_summary = {"by_strategy": {}}
    bands = {}
    spot_frames = []
    out.mkdir(parents=True, exist_ok=False)
    definitions = () if plugin_evidence else cfg.strategies
    prior_count = max((resolve_rule(d).requirements.prior_trading_sessions for d in definitions), default=0)
    warm_start = start_dt
    for _ in range(prior_count):
        before = expected_sessions(warm_start - timedelta(days=30), warm_start - timedelta(days=1))
        if not before:
            raise ValueError("Missing prior trading calendar")
        warm_start = date.fromisoformat(max(before))
    all_days = expected_sessions(warm_start, end_dt)
    with duckdb.connect(str(db_path), read_only=True) as con:
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        has_spot = "index_1m" in tables
        has_options = "opt_rolling_1m" in tables
        for day, grid in all_days.items():
            spot = (
                con.execute(
                    "SELECT ts, open, high, low, close, volume FROM index_1m "
                    "WHERE underlying='NIFTY' AND ts>=? AND ts<? ORDER BY ts",
                    [grid.start, grid.stop],
                ).df()
                if has_spot
                else pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
            )
            if spot["ts"].tolist() != list(grid):
                issues.setdefault(day, []).append("missing_or_invalid_spot_grid")
            else:
                import numpy as np
                prices = spot[["open", "high", "low", "close"]]
                if not (np.isfinite(prices).all().all() and (prices > 0).all().all()
                        and prices.low.eq(prices.min(axis=1)).all()
                        and prices.high.eq(prices.max(axis=1)).all()):
                    issues.setdefault(day, []).append("invalid_spot_prices")
            spot_frames.append(spot)
            spot_frames = spot_frames[-(prior_count + 1):]
            if day not in sessions:
                continue
            if not spot.empty:
                seen.add(day)
            spot_rows += len(spot)
            expiry, step, flag = contracts.get(day, (None, None, "WEEK"))
            if not expiry:
                issues.setdefault(day, []).append("missing_verified_near_expiry_or_terms")
            raw = pd.DataFrame()
            if has_options:
                raw = con.execute(
                    "SELECT * FROM opt_rolling_1m WHERE underlying='NIFTY' AND ts>=? AND ts<? "
                    "AND expiry_flag=? AND expiry_code=1 ORDER BY ts",
                    [grid.start, grid.stop, flag],
                ).df()
                if not raw.empty:
                    raw["opt_type"] = raw["opt_type"].str.upper().replace({"CALL": "CE", "PUT": "PE"})
            raw_rows += len(raw)
            valid_option_rows_day = 0
            parts = []
            for d in definitions:
                overrides = session_overrides(day)
                session_grid = grid if overrides else None
                effective = replace(d, strike_step=step or d.strike_step, **overrides)
                rule = resolve_rule(effective, session_grid=session_grid)
                signals = []
                if not spot.empty:
                    ctx = build_session_context(
                        pd.concat(spot_frames, ignore_index=True), day, as_of_ts=grid.stop,
                        prior_trading_sessions=rule.requirements.prior_trading_sessions,
                        strike_step=effective.strike_step,
                    )
                    result = rule.evaluate_context(ctx)
                    if not result.ready:
                        issues.setdefault(day, []).append(f"{d.id}:{result.reason}")
                    signals = result.signal_list
                parts.append(generate_candidate_signals(
                    spot, strategies=[(d.id, d.kind)], step=effective.strike_step,
                    exit_at=effective.exit_at, square_off_cutoff=effective.square_off_cutoff,
                    entry_until=effective.entry_until, expiry_registry=reg, expiry_flag=flag,
                    evaluated_signals=signals, session_grid=session_grid,
                ))
            candidates = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
            cache = {}
            if not raw.empty:
                for (rel, side), group in raw.groupby(["rel_strike", "opt_type"], sort=True):
                    raw_gap_checked += 1
                    valid_mask = _valid_raw_mask(group) & pd.to_numeric(group["volume"], errors="coerce").gt(0)
                    valid_option_rows_day += int(valid_mask.sum())
                    valid_ts = set(group.loc[valid_mask, "ts"].astype(int).tolist())
                    missing_ts = [t for t in grid if t not in valid_ts]
                    if not missing_ts and group["ts"].tolist() == list(grid):
                        cache[(day, "NIFTY", flag, 1, int(rel), side)] = "cached"
                    elif missing_ts:
                        raw_gap_series += 1
                        raw_gap_minutes += len(missing_ts)
                        if len(raw_gap_examples) < 12:
                            raw_gap_examples.append({
                                "day": day,
                                "expiry_flag": flag,
                                "rel_strike": int(rel),
                                "opt_type": side,
                                "observed_minutes": len(grid) - len(missing_ts),
                                "missing_minutes": len(missing_ts),
                                "missing_sample": [_ist_hhmm(t) for t in missing_ts[:8]],
                            })
                if expiry:
                    view, _ = build_verified_option_view(raw, spot, expiry_registry=reg,
                                                         contract_terms=terms, strict=False)
                    terms_missing_rows += int(view.lot_size.isna().sum())
            if plugin_evidence and valid_option_rows_day == 0:
                issues.setdefault(day, []).append("missing_options")
            detail, summary = build_coverage_report(candidates, raw, spot, expiry_registry=reg)
            for key, value in summary.items():
                if isinstance(value, int):
                    cov_summary[key] = cov_summary.get(key, 0) + value
            for name, counts in summary["by_strategy"].items():
                accum = cov_summary["by_strategy"].setdefault(name, {})
                for key, value in counts.items():
                    accum[key] = accum.get(key, 0) + value
            for band in summary["strike_band_coverage"]:
                item = bands.setdefault(band["offset"], dict(band, candidates_covered=0))
                item["candidates_covered"] += band["candidates_covered"]
            slots = build_signal_manifest(candidates, cache_status=cache)
            needed = slots.loc[slots["cache_state"] != "cached"] if len(slots) else slots
            cached += len(slots) - len(needed)
            missing += len(needed)
            for name, frame in (("candidates", candidates), ("coverage-detail", detail),
                                ("missing-requests", needed)):
                path = out / f"{name}.csv"
                frame.to_csv(path, mode="a", header=not path.exists(), index=False)

    for item in bands.values():
        item["pct"] = round(100 * item["candidates_covered"] / max(1, cov_summary["total_candidates"]), 1)
    cov_summary["strike_band_coverage"] = list(bands.values())
    if plugin_evidence and not raw_rows:
        issues.setdefault("options", []).append("missing_options")
    terms_verified = bool(sessions and len(contracts) == len(sessions) and not terms_missing_rows)
    evidence_complete = bool(terms_verified and not issues and
                             cov_summary["ready_for_backtest"] == cov_summary["total_candidates"])
    if not expiry_registry_path:
        status = "DIAGNOSTIC_NO_EXPIRY_REGISTRY"
    elif not contract_terms_path:
        status = "DIAGNOSTIC_NO_CONTRACT_TERMS"
    elif not evidence_complete:
        status = "INCOMPLETE_EVIDENCE"
    else:
        status = "VERIFIED_READY"

    cov_payload = {
        **cov_summary,
        "status": status,
        "spot_rows": spot_rows,
        "session_issues": issues,
        "expected_sessions": list(sessions),
        "spot_sessions": len(seen),
        **({"excluded_sessions": excluded_sessions} if excluded_sessions else {}),
        "raw_option_rows": raw_rows,
        "raw_option_gaps": {
            "series_checked": raw_gap_checked,
            "series_with_minute_gaps": raw_gap_series,
            "total_missing_minutes": raw_gap_minutes,
            "examples": raw_gap_examples,
        },
        "missing_slots": missing,
        "cached_slots": cached,
        "estimated_1day_requests": missing,
        "has_expiry_registry": bool(expiry_registry_path),
        "has_contract_terms": bool(contract_terms_path),
        "contract_terms_rows": len(terms) if terms is not None else 0,
        "terms_verified": terms_verified,
        "terms_missing_rows": terms_missing_rows,
    }
    (out / "coverage.json").write_text(json.dumps(cov_payload, indent=2, sort_keys=True), encoding="utf-8")

    from prism.core.context import source_revision_and_hashes

    src_meta = source_revision_and_hashes()
    manifest = {
        "schema_version": 1,
        **({"plugin_evidence": True} if plugin_evidence else {}),
        "status": status,
        "read_only": True,
        "network_calls": 0,
        "database_path": str(db_path),
        "database_sha256": _sha256_file(db_path),
        "start_date": start_dt.isoformat(),
        "warm_start": warm_start.isoformat(),
        **({"special_sessions": active_special} if (active_special := {d: v for d, v in special_policy().items() if d in sessions}) else {}),
        **({"excluded_sessions": excluded_sessions} if excluded_sessions else {}),
        "expected_sessions": list(sessions),
        "end_date": end_dt.isoformat(),
        "config_path": str(Path(config_path)),
        "config_sha256": _sha256_file(Path(config_path)),
        "expiry_registry_path": str(Path(expiry_registry_path)) if expiry_registry_path else None,
        "expiry_registry_sha256": _sha256_file(Path(expiry_registry_path)) if expiry_registry_path else None,
        "contract_terms_path": str(Path(contract_terms_path)) if contract_terms_path else None,
        "contract_terms_sha256": _sha256_file(Path(contract_terms_path)) if contract_terms_path else None,
        "git_revision": src_meta["git_revision"],
        "src_dirty": src_meta["src_dirty"],
        "code_fingerprint": src_meta["code_fingerprint"],
        "source_files": src_meta["source_files"],
        "strategies": [
            {
                "id": d.id,
                "version": d.version,
                "kind": d.kind,
                "fingerprint": strategy_fingerprint(d, cfg.execution),
            }
            for d in cfg.strategies
        ],
        "capital": cfg.capital,
        "execution": cfg.execution,
        "coverage_status": status,
        "evidence_complete": evidence_complete,
        "live_enabled": False,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    exit_code = 0 if evidence_complete else 1
    return exit_code, manifest
