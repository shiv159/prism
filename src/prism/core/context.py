"""Read-only strategy evaluation context, requirements, derived bars, and fingerprints.

Pure zero-I/O module shared by planner, historical replay, export parity, and paper session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
import json
from typing import Any, Literal

import pandas as pd

from prism.core.decisions import (
    IST,
    MINUTE_SECONDS,
    SpotSignal,
    ts_to_ist_date,
    ts_to_ist_time,
    validate_cutoffs,
)
from prism.core.strike import resolve_option_strike

REGULAR_SESSION_BARS = 375
_SESSION_OPEN_IST = time(9, 15)
_SESSION_LAST_OPEN_IST = time(15, 29)


@dataclass(frozen=True)
class DataRequirements:
    """Declared input history requirements for a registered rule."""

    prior_trading_sessions: int = 0
    min_completed_bars: int = 1
    interval: str = "1m"
    indicator_init: str = "current_session"
    reset_policy: str = "daily"
    require_full_prior_session: bool = False
    signal_symbol: str = "NIFTY"
    signal_exchange: str = "NSE_INDEX"
    required_fields: tuple[str, ...] = ("open", "high", "low", "close")
    optional_fields: tuple[str, ...] = ("volume", "oi")
    derived_intervals: tuple[str, ...] = ()
    calendar: str = "NSE/Asia_Kolkata"
    bar_label: str = "utc_epoch_open_seconds"
    completion: str = "closed_only"
    gap_policy: str = "halt"


@dataclass(frozen=True)
class EvaluationResult:
    """Result of evaluating a rule against a read-only StrategyContext."""

    signals: tuple[SpotSignal, ...]
    ready: bool
    reason: str = "ok"

    @property
    def signal_list(self) -> list[SpotSignal]:
        return list(self.signals)


def _is_full_regular_session(frame: pd.DataFrame) -> bool:
    if frame.empty or len(frame) < REGULAR_SESSION_BARS:
        return False
    ordered = frame.sort_values("ts", kind="mergesort")
    ts_vals = ordered["ts"].astype("int64").tolist()
    if len(ts_vals) != REGULAR_SESSION_BARS:
        return False
    if ts_to_ist_time(ts_vals[0]) != _SESSION_OPEN_IST:
        return False
    if ts_to_ist_time(ts_vals[-1]) != _SESSION_LAST_OPEN_IST:
        return False
    return all(b - a == MINUTE_SECONDS for a, b in zip(ts_vals, ts_vals[1:]))


def _is_contiguous_from_open(frame: pd.DataFrame, count: int) -> bool:
    """Return True iff the first `count` bars are contiguous 1-minute bars (no gaps)."""
    if len(frame) < count:
        return False
    ordered = frame.sort_values("ts", kind="mergesort").iloc[:count]
    ts_vals = ordered["ts"].astype("int64").tolist()
    return all(b - a == MINUTE_SECONDS for a, b in zip(ts_vals, ts_vals[1:]))


@dataclass(frozen=True)
class StrategyContext:
    """Read-only causal view handed to a rule evaluator (no future data, no I/O)."""

    session_date: str
    as_of_ts: int
    session_spot: pd.DataFrame
    prior_sessions: tuple[tuple[str, pd.DataFrame], ...] = ()
    derived_bars: dict[str, pd.DataFrame] = field(default_factory=dict)
    strike_step: int = 50

    def __post_init__(self) -> None:
        if self.strike_step <= 0:
            raise ValueError(f"strike_step must be positive, got {self.strike_step}")
        as_of = int(self.as_of_ts)
        object.__setattr__(self, "as_of_ts", as_of)

        cur = self.session_spot.copy()
        if not cur.empty:
            cur = cur.sort_values("ts", kind="mergesort").reset_index(drop=True)
            if (cur["ts"].astype("int64") + MINUTE_SECONDS > as_of).any():
                raise ValueError(
                    f"StrategyContext contains future bar closing after as_of_ts={as_of}"
                )
        object.__setattr__(self, "session_spot", cur)

        frozen_prior: list[tuple[str, pd.DataFrame]] = []
        for p_date, p_df in self.prior_sessions:
            if str(p_date) >= str(self.session_date):
                raise ValueError(
                    f"Prior session {p_date} must strictly precede {self.session_date}"
                )
            frozen_prior.append((str(p_date), p_df.copy().sort_values("ts", kind="mergesort").reset_index(drop=True)))
        object.__setattr__(self, "prior_sessions", tuple(frozen_prior))

        copied_derived = {k: v.copy() for k, v in self.derived_bars.items()}
        object.__setattr__(self, "derived_bars", copied_derived)


def build_derived_5m_bars(
    session_spot: pd.DataFrame,
    *,
    as_of_ts: int | None = None,
) -> pd.DataFrame:
    """Build complete 5m OHLCV bars aligned to 09:15 IST; never forward-fill gaps."""
    cols = ["ts", "open", "high", "low", "close", "volume"]
    if session_spot.empty:
        return pd.DataFrame(columns=cols)
    ordered = session_spot.sort_values("ts", kind="mergesort").reset_index(drop=True)
    if as_of_ts is not None:
        ordered = ordered.loc[ordered["ts"].astype("int64") + MINUTE_SECONDS <= int(as_of_ts)]
    if ordered.empty:
        return pd.DataFrame(columns=cols)

    day_str = ts_to_ist_date(int(ordered["ts"].iloc[0]))
    y, m, d = map(int, day_str.split("-"))
    anchor = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
    bucket_sec = 5 * MINUTE_SECONDS

    by_bucket: dict[int, list[dict[str, Any]]] = {}
    for row in ordered.to_dict("records"):
        ts = int(row["ts"])
        if ts < anchor:
            continue
        bucket_open = anchor + ((ts - anchor) // bucket_sec) * bucket_sec
        by_bucket.setdefault(bucket_open, []).append(row)

    out_rows: list[dict[str, Any]] = []
    for bucket_open in sorted(by_bucket):
        grp = by_bucket[bucket_open]
        expected_ts = [bucket_open + i * MINUTE_SECONDS for i in range(5)]
        got_ts = sorted(int(r["ts"]) for r in grp)
        if got_ts != expected_ts:
            continue
        if as_of_ts is not None and bucket_open + bucket_sec > int(as_of_ts):
            continue
        grp_sorted = sorted(grp, key=lambda r: int(r["ts"]))
        out_rows.append(
            {
                "ts": bucket_open,
                "open": float(grp_sorted[0]["open"]),
                "high": max(float(r["high"]) for r in grp_sorted),
                "low": min(float(r["low"]) for r in grp_sorted),
                "close": float(grp_sorted[-1]["close"]),
                "volume": sum(float(r.get("volume", 0.0)) for r in grp_sorted),
            }
        )
    return pd.DataFrame(out_rows, columns=cols)


def build_session_context(
    all_spot: pd.DataFrame,
    session_date: str,
    *,
    as_of_ts: int,
    prior_trading_sessions: int = 0,
    strike_step: int = 50,
    include_5m: bool = False,
) -> StrategyContext:
    """Build a causal StrategyContext for `session_date` up to `as_of_ts`."""
    if all_spot.empty:
        return StrategyContext(
            session_date=session_date,
            as_of_ts=as_of_ts,
            session_spot=all_spot.copy(),
            prior_sessions=(),
            strike_step=strike_step,
        )
    work = all_spot.copy()
    work["_ist_date"] = [ts_to_ist_date(int(t)) for t in work["ts"]]
    cur = work.loc[
        (work["_ist_date"] == session_date)
        & (work["ts"].astype("int64") + MINUTE_SECONDS <= int(as_of_ts))
    ].drop(columns=["_ist_date"])

    prior_list: list[tuple[str, pd.DataFrame]] = []
    if prior_trading_sessions > 0:
        prior_dates = sorted({d for d in work["_ist_date"].unique() if d < session_date})
        selected = prior_dates[-prior_trading_sessions:]
        for p_date in selected:
            p_df = work.loc[work["_ist_date"] == p_date].drop(columns=["_ist_date"])
            prior_list.append((p_date, p_df))

    derived: dict[str, pd.DataFrame] = {}
    if include_5m:
        derived["5m"] = build_derived_5m_bars(cur, as_of_ts=as_of_ts)

    return StrategyContext(
        session_date=session_date,
        as_of_ts=as_of_ts,
        session_spot=cur,
        prior_sessions=tuple(prior_list),
        derived_bars=derived,
        strike_step=strike_step,
    )


def evaluate_previous_day_breakout(
    context: StrategyContext,
    *,
    rr: float = 2.0,
    exit_at: str = "15:05",
    square_off_cutoff: str = "15:10",
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH",
    strike_offset: int = 0,
    session_grid: range | None = None,
) -> EvaluationResult:
    """Third opt-in fixture rule: break of prior full trading session high/low."""
    t_exit, _ = validate_cutoffs(exit_at, square_off_cutoff, session_grid=session_grid)
    if rr <= 0:
        raise ValueError("rr must be > 0")
    if not context.prior_sessions:
        return EvaluationResult(signals=(), ready=False, reason="history_incomplete")
    _, prev_df = context.prior_sessions[-1]
    if not _is_full_regular_session(prev_df):
        return EvaluationResult(signals=(), ready=False, reason="history_incomplete")

    prev_high = float(prev_df["high"].max())
    prev_low = float(prev_df["low"].min())
    cur = context.session_spot
    if len(cur) < 2:
        return EvaluationResult(signals=(), ready=False, reason="warming_up")

    signals: list[SpotSignal] = []
    for idx in range(1, len(cur)):
        ts = int(cur.iloc[idx]["ts"])
        if ts_to_ist_time(ts) >= t_exit:
            break
        prev_close = float(cur.iloc[idx - 1]["close"])
        curr_close = float(cur.iloc[idx]["close"])
        if prev_close <= prev_high and curr_close > prev_high:
            direction = 1
            side: Literal["CE", "PE"] = "CE"
            stop_spot = float(cur.iloc[idx]["low"])
        elif prev_close >= prev_low and curr_close < prev_low:
            direction = -1
            side = "PE"
            stop_spot = float(cur.iloc[idx]["high"])
        else:
            continue
        if side_filter != "BOTH" and side != side_filter:
            continue
        risk = abs(curr_close - stop_spot)
        if risk <= 0.0:
            continue
        target_spot = curr_close + direction * float(rr) * risk
        strike = resolve_option_strike(curr_close, context.strike_step, side, strike_offset)
        signals.append(
            SpotSignal(
                ts=ts,
                direction=direction,
                side=side,
                strike=strike,
                decision_close=curr_close,
                stop_spot=stop_spot,
                target_spot=target_spot,
                reason="previous_day_breakout",
            )
        )
    return EvaluationResult(signals=tuple(signals), ready=True, reason="ok")


def _normalize_value(val: Any) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, Decimal):
        return "0" if val == 0 else format(val.normalize(), "f")
    if isinstance(val, float):
        return format(val, ".12g")
    if isinstance(val, dict):
        return {str(k): _normalize_value(val[k]) for k in sorted(val)}
    if isinstance(val, (list, tuple)):
        return [_normalize_value(x) for x in val]
    return val


def canonical_strategy_config(defn: Any, execution: dict[str, Any] | None = None) -> str:
    """Return canonical sorted UTF-8 JSON for fingerprinting without secrets or paths."""
    exec_clean = {
        k: v
        for k, v in (execution or {}).items()
        if k in ("brokerage_per_order", "slippage_ticks", "entry_until", "exit_at", "square_off_cutoff", "rest_timeout_seconds", "max_quote_age_seconds")
        or (k == "research_entry_delay" and v)
    }
    payload = {
        "schema_version": 2,
        "id": defn.id,
        "version": str(defn.version),
        "kind": str(defn.kind),
        "underlying": str(defn.underlying),
        "exchange": str(defn.exchange),
        "interval": str(defn.interval),
        "product": str(defn.product),
        "parameters": _normalize_value(dict(defn.parameters)),
        "side_filter": str(defn.side_filter),
        "strike_step": int(defn.strike_step),
        "strike_offset": int(defn.strike_offset),
        "expiry_policy": str(defn.expiry_policy),
        "lots": int(defn.lots),
        "lot_size": int(defn.lot_size),
        "entry_until": str(defn.entry_until),
        "exit_at": str(defn.exit_at),
        "square_off_cutoff": str(defn.square_off_cutoff),
        "max_daily_loss": _normalize_value(float(defn.max_daily_loss)),
        "max_trades_per_day": int(defn.max_trades_per_day),
        "option_sl_pct": _normalize_value(Decimal(str(getattr(defn, "option_sl_pct", "0.20")))),
        "option_target_pct": _normalize_value(Decimal(str(getattr(defn, "option_target_pct", "0.40")))),
        "overall_sl_mtm": _normalize_value(Decimal(str(getattr(defn, "overall_sl_mtm", "2400")))),
        "fee_reserve": _normalize_value(Decimal(str(getattr(defn, "fee_reserve", "100")))),
        "slippage_reserve": _normalize_value(Decimal(str(getattr(defn, "slippage_reserve", "0")))),
        "execution": _normalize_value(exec_clean),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def strategy_fingerprint(defn: Any, execution: dict[str, Any] | None = None) -> str:
    """SHA-256 fingerprint of effective normalized strategy and execution settings."""
    return sha256(canonical_strategy_config(defn, execution).encode("utf-8")).hexdigest()


def compute_decision_id(
    *,
    session_date: str,
    strategy_id: str,
    strategy_version: str,
    config_fingerprint: str,
    underlying: str,
    bar_ts: int,
    direction: int,
) -> str:
    """Stable unique decision ID from strategy identity, bar open, and direction."""
    raw = f"{session_date}|{strategy_id}|{strategy_version}|{config_fingerprint}|{underlying.upper()}|{int(bar_ts)}|{int(direction)}"
    return sha256(raw.encode("utf-8")).hexdigest()[:24]


def source_revision_and_hashes(repo_root=None) -> dict[str, Any]:
    """Capture git revision, dirty status, and sorted SHA-256 hashes of src/prism/**/*.py."""
    from pathlib import Path
    import subprocess

    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[3]
    src_root = root / "src" / "prism"
    file_hashes: dict[str, str] = {}
    if src_root.is_dir():
        for fp in sorted(src_root.rglob("*.py")):
            rel = fp.relative_to(root).as_posix()
            file_hashes[rel] = sha256(fp.read_bytes()).hexdigest()

    revision: str | None = None
    dirty: bool | None = None
    try:
        r_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r_proc.returncode == 0:
            revision = r_proc.stdout.strip() or None
        s_proc = subprocess.run(
            ["git", "status", "--porcelain", "--", "src/prism"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if s_proc.returncode == 0:
            dirty = bool(s_proc.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        revision = None
        dirty = None

    digest = sha256(
        json.dumps(file_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "git_revision": revision,
        "src_dirty": dirty,
        "code_fingerprint": digest,
        "source_files": file_hashes,
    }


__all__ = [
    "DataRequirements",
    "EvaluationResult",
    "REGULAR_SESSION_BARS",
    "StrategyContext",
    "build_derived_5m_bars",
    "build_session_context",
    "canonical_strategy_config",
    "compute_decision_id",
    "evaluate_previous_day_breakout",
    "source_revision_and_hashes",
    "strategy_fingerprint",
]
