"""Shared pure zero-I/O session timing, contract lock, signal, and exit decision rules.

Used identically by historical replay, contract planning, and single-strategy
Analyzer paper execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal

IST = timezone(timedelta(hours=5, minutes=30))
_IST = IST  # Backwards-compatible alias for existing internal imports.
MINUTE_SECONDS = 60
MAX_ENTRY_UNTIL = time(15, 0)
MAX_EXIT_AT = time(15, 5)
MAX_SQUARE_OFF_CUTOFF = time(15, 10)


@dataclass(frozen=True)
class SpotSignal:
    ts: int
    direction: int
    side: Literal["CE", "PE"]
    strike: int
    decision_close: float
    stop_spot: float
    target_spot: float
    reason: str = "orb_breakout"


@dataclass(frozen=True)
class LockedContract:
    """Immutable option contract identity locked at signal/decision time."""

    underlying: str
    expiry: date
    strike: Decimal
    opt_type: Literal["CE", "PE"]
    lot_size: int
    tick_size: Decimal = Decimal("0.05")
    exchange: str = "NFO"
    product: str = "MIS"

    def __post_init__(self) -> None:
        u = str(self.underlying).strip().upper()
        side = str(self.opt_type).strip().upper()
        exch = str(self.exchange).strip().upper()
        prod = str(self.product).strip().upper()
        if not u:
            raise ValueError("underlying must be non-empty")
        if side not in ("CE", "PE"):
            raise ValueError(f"opt_type must be 'CE' or 'PE', got {self.opt_type!r}")
        if (
            not isinstance(self.strike, Decimal)
            or not self.strike.is_finite()
            or self.strike <= 0
        ):
            raise ValueError(f"strike must be a positive Decimal, got {self.strike!r}")
        if (
            not isinstance(self.lot_size, int)
            or isinstance(self.lot_size, bool)
            or self.lot_size <= 0
        ):
            raise ValueError(
                f"lot_size must be a positive integer, got {self.lot_size!r}"
            )
        if (
            not isinstance(self.tick_size, Decimal)
            or not self.tick_size.is_finite()
            or self.tick_size <= 0
        ):
            raise ValueError(
                f"tick_size must be a positive Decimal, got {self.tick_size!r}"
            )
        if prod != "MIS":
            raise ValueError(
                f"MVP intraday options require product='MIS', got {self.product!r}"
            )
        object.__setattr__(self, "underlying", u)
        object.__setattr__(self, "opt_type", side)
        object.__setattr__(self, "exchange", exch)
        object.__setattr__(self, "product", prod)

    @property
    def identity_tuple(self) -> tuple[str, str, Decimal, str]:
        return (self.underlying, self.expiry.isoformat(), self.strike, self.opt_type)

    @property
    def symbol(self) -> str:
        strike_num = (
            int(self.strike)
            if self.strike == self.strike.to_integral_value()
            else self.strike
        )
        return (
            f"{self.underlying}{self.expiry:%d%b%y}{strike_num}{self.opt_type}".upper()
        )


@dataclass(frozen=True)
class ExitTrigger:
    """Exit decision emitted on a completed Spot bar; fills no earlier than earliest_fill_ts."""

    reason: Literal["stop", "target", "scheduled", "loss_limit"]
    signal_bar_ts: int
    earliest_fill_ts: int


@dataclass(frozen=True)
class DecisionRecord:
    """Structured audit record for every strategy decision (entered, skipped, or exited)."""

    run_id: str
    strategy: str
    strategy_version: str
    bar_ts: int
    decision_ts: int
    action: str
    reason: str
    symbol: str | None = None
    qty: int = 0
    stop_spot: float | None = None
    target_spot: float | None = None
    data_source: str = ""


def parse_hhmm(value: str, label: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError as exc:
        raise ValueError(f"{label} must be HH:MM, got {value!r}") from exc


def validate_cutoffs(
    exit_at: str,
    square_off_cutoff: str,
    *,
    entry_until: str | None = None,
    session_grid: range | None = None,
) -> tuple[time, time]:
    t_exit = parse_hhmm(exit_at, "exit_at")
    t_cutoff = parse_hhmm(square_off_cutoff, "square_off_cutoff")
    if session_grid is not None:
        first, end = map(ts_to_ist_time, (session_grid.start, session_grid.stop))
        entry = parse_hhmm(entry_until, "entry_until") if entry_until is not None else None
        if not (first < t_exit < t_cutoff < end and (entry is None or first < entry < t_exit)):
            raise ValueError("Trading cutoffs must fit inside verified session hours")
        return t_exit, t_cutoff
    if t_exit > MAX_EXIT_AT:
        raise ValueError(f"exit_at must be <= 15:05 IST (got {exit_at})")
    if t_cutoff > MAX_SQUARE_OFF_CUTOFF:
        raise ValueError(
            f"square_off_cutoff must be <= 15:10 IST (got {square_off_cutoff})"
        )
    if t_exit >= t_cutoff:
        raise ValueError(
            f"exit_at ({exit_at}) must be strictly before square_off_cutoff ({square_off_cutoff})"
        )
    if entry_until is not None:
        t_entry = parse_hhmm(entry_until, "entry_until")
        if t_entry > MAX_ENTRY_UNTIL:
            raise ValueError(f"entry_until must be <= 15:00 IST (got {entry_until})")
        if t_entry >= t_exit:
            raise ValueError(
                f"entry_until ({entry_until}) must be strictly before exit_at ({exit_at})"
            )
    return t_exit, t_cutoff


def ts_to_ist_datetime(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(IST)


def ts_to_ist_time(ts: int) -> time:
    return ts_to_ist_datetime(ts).time()


def ts_to_ist_date(ts: int) -> str:
    return ts_to_ist_datetime(ts).date().isoformat()


def is_entry_window_open(entry_ts: int, entry_until: time = MAX_ENTRY_UNTIL) -> bool:
    """Return True when a scheduled entry open timestamp is strictly before entry_until IST."""
    return ts_to_ist_time(entry_ts) < entry_until


def evaluate_exit_trigger(
    signal: SpotSignal,
    *,
    bar_ts: int,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    exit_at: time = MAX_EXIT_AT,
    loss_limit_hit: bool = False,
) -> ExitTrigger | None:
    """Evaluate causal exit priority on a completed Spot minute bar.

    - Stop uses the adverse Spot extreme (`low` for CE, `high` for PE) and wins ties.
    - Target uses Spot `close`.
    - Scheduled exit triggers when bar close (`bar_ts + 60`) reaches `exit_at` IST
      (e.g. the 15:04 candle closing at 15:05 queues the 15:05 open exit).
    """
    adverse = float(bar_low) if signal.direction == 1 else float(bar_high)
    favorable = float(bar_close)
    bar_open_ts = int(bar_ts)
    bar_close_ts = bar_open_ts + MINUTE_SECONDS

    reason: Literal["stop", "target", "scheduled", "loss_limit"] | None = None
    if signal.direction * (adverse - float(signal.stop_spot)) <= 0.0:
        reason = "stop"
    elif loss_limit_hit:
        reason = "loss_limit"
    elif signal.direction * (favorable - float(signal.target_spot)) >= 0.0:
        reason = "target"
    elif ts_to_ist_time(bar_close_ts) >= exit_at:
        reason = "scheduled"

    if reason is None:
        return None
    return ExitTrigger(
        reason=reason,
        signal_bar_ts=bar_open_ts,
        earliest_fill_ts=bar_close_ts,
    )


def validate_entry_delay(entry_delay) -> int:
    """Require a non-negative integer bar delay (excluding booleans)."""
    if type(entry_delay) is not int or entry_delay < 0:
        raise ValueError("entry_delay must be a non-negative integer")
    return entry_delay


REPLAY_MODES = ("strict", "rms_simulation")


def validate_replay_mode(replay_mode: str | None) -> str:
    """Require 'strict' (abort on unfunded entry) or 'rms_simulation' (reject and continue)."""
    if replay_mode is None:
        return "strict"
    if not isinstance(replay_mode, str) or replay_mode not in REPLAY_MODES:
        raise ValueError(
            f"replay_mode must be one of {REPLAY_MODES}, got {replay_mode!r}"
        )
    return replay_mode


def entry_block(strategy, signal_ts, fill_ts, trades, pnl, *, entry_delay=0):
    """Require the scheduled fill minute within the current session."""
    entry_delay = validate_entry_delay(entry_delay)
    if fill_ts != signal_ts + (1 + entry_delay) * MINUTE_SECONDS or ts_to_ist_date(
        signal_ts
    ) != ts_to_ist_date(fill_ts):
        return "missing_entry_minute"
    if ts_to_ist_date(fill_ts) > str(strategy.expiry):
        return "expired_contract"
    if trades >= getattr(strategy, "max_trades_per_day", float("inf")):
        return "trade_limit"
    if pnl <= -getattr(strategy, "max_daily_loss", float("inf")):
        return "loss_limit"
    return None


def option_bar_error(bar):
    import math

    if bar is None:
        return "missing_option_bar"
    if bar.get("fill_source") != "REAL" or bar.get("estimated"):
        return "non_real_or_estimated_option_bar"
    try:
        volume = float(bar.get("volume", 0))
        if not math.isfinite(volume) or volume <= 0:
            return "zero_volume_option_bar"
        o, h, l, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
        if (
            not all(math.isfinite(x) for x in (o, h, l, c))
            or not 0 < l <= min(o, c) <= max(o, c) <= h
        ):
            return "invalid_option_bar"
    except (KeyError, TypeError, ValueError):
        return "invalid_option_bar"
    return None
