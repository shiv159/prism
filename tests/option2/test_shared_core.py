"""Tests for shared pure strategy, session timing, contract lock, and config registry."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from prism.core.decisions import (
    IST,
    MAX_ENTRY_UNTIL,
    MAX_EXIT_AT,
    MAX_SQUARE_OFF_CUTOFF,
    DecisionRecord,
    ExitTrigger,
    LockedContract,
    SpotSignal,
    evaluate_exit_trigger,
    is_entry_window_open,
    ts_to_ist_date,
    ts_to_ist_time,
    validate_cutoffs,
)


def _bar_ts(hour: int, minute: int, day: str = "2026-03-09") -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour, minute, tzinfo=IST).timestamp())


def test_cutoff_constants_and_validation() -> None:
    assert MAX_ENTRY_UNTIL == time(15, 0)
    assert MAX_EXIT_AT == time(15, 5)
    assert MAX_SQUARE_OFF_CUTOFF == time(15, 10)
    t_exit, t_cutoff = validate_cutoffs("15:05", "15:10")
    assert (t_exit, t_cutoff) == (time(15, 5), time(15, 10))
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:10", entry_until="15:01")
    with pytest.raises(ValueError):
        validate_cutoffs("15:00", "15:10", entry_until="15:00")
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:05", entry_until="14:55")
    with pytest.raises(ValueError):
        validate_cutoffs("15:06", "15:10")
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:11")


def test_locked_contract_identity_and_symbol_formatting() -> None:
    c = LockedContract(
        underlying="nifty",
        expiry=date(2026, 3, 10),
        strike=Decimal("25000"),
        opt_type="ce",
        lot_size=65,
        tick_size=Decimal("0.05"),
    )
    assert c.underlying == "NIFTY"
    assert c.opt_type == "CE"
    assert c.identity_tuple == ("NIFTY", "2026-03-10", Decimal("25000"), "CE")
    assert c.symbol == "NIFTY10MAR2625000CE"
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("25000"), "XX", 65)
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("0"), "CE", 65)
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("25000"), "CE", 0)


def test_evaluate_exit_trigger_stop_priority_and_next_open_time() -> None:
    sig_ce = SpotSignal(
        ts=_bar_ts(9, 30),
        direction=1,
        side="CE",
        strike=25000,
        decision_close=25020.0,
        stop_spot=24998.0,
        target_spot=25064.0,
    )
    # Both stop (low <= 24998) and target (close >= 25064) hit on same bar -> STOP wins!
    trig = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(9, 31),
        bar_high=25070.0,
        bar_low=24990.0,
        bar_close=25065.0,
        exit_at=time(15, 5),
    )
    assert isinstance(trig, ExitTrigger)
    assert trig.reason == "stop"
    assert trig.signal_bar_ts == _bar_ts(9, 31)
    assert trig.earliest_fill_ts == _bar_ts(9, 32)

    # Target only (close >= target, low > stop)
    trig_t = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(9, 31),
        bar_high=25070.0,
        bar_low=25010.0,
        bar_close=25064.0,
        exit_at=time(15, 5),
    )
    assert trig_t is not None and trig_t.reason == "target"

    # High touches target, close does NOT -> no target exit yet.
    assert (
        evaluate_exit_trigger(
            sig_ce,
            bar_ts=_bar_ts(9, 31),
            bar_high=25080.0,
            bar_low=25010.0,
            bar_close=25050.0,
            exit_at=time(15, 5),
        )
        is None
    )

    # Scheduled exit fires on 15:04 candle (closing at 15:05) for earliest fill 15:05 open.
    trig_sched = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(15, 4),
        bar_high=25025.0,
        bar_low=25015.0,
        bar_close=25020.0,
        exit_at=time(15, 5),
    )
    assert trig_sched is not None
    assert trig_sched.reason == "scheduled"
    assert trig_sched.earliest_fill_ts == _bar_ts(15, 5)


def test_evaluate_exit_trigger_pe_uses_high_as_adverse() -> None:
    sig_pe = SpotSignal(
        ts=_bar_ts(9, 30),
        direction=-1,
        side="PE",
        strike=25000,
        decision_close=24980.0,
        stop_spot=25002.0,
        target_spot=24936.0,
    )
    trig = evaluate_exit_trigger(
        sig_pe,
        bar_ts=_bar_ts(9, 31),
        bar_high=25002.0,
        bar_low=24970.0,
        bar_close=24975.0,
        exit_at=time(15, 5),
    )
    assert trig is not None and trig.reason == "stop"


def test_entry_window_and_ist_helpers() -> None:
    assert ts_to_ist_date(_bar_ts(9, 15)) == "2026-03-09"
    assert ts_to_ist_time(_bar_ts(14, 59)) == time(14, 59)
    assert is_entry_window_open(_bar_ts(14, 59), time(15, 0)) is True
    assert is_entry_window_open(_bar_ts(15, 0), time(15, 0)) is False
