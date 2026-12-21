"""Regression tests locking in all DirectDispatcher / DirectLedger review blockers."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from prism.live.direct_runner import ValidationError
from tests.option2.test_direct_runner import (
    AT,
    SYM_25000,
    FakeOpenAlgoServer,
    _make_dispatcher,
    _req,
)


def test_missing_mark_blocks_entries_as_unknown_exposure(tmp_path: Path) -> None:
    d = AT.date().isoformat()
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server, max_daily_loss=Decimal("500"))
    assert disp.enter(_req())["status"] == "sent"
    assert disp.reconcile(d)["ok"] is True

    # Missing mark on open position MUST NOT report zero loss or halted=False!
    risk = disp.check_daily_loss(d, marks={})
    assert risk["halted"] is True
    assert risk["reason"] == "UNKNOWN_EXPOSURE"
    assert risk["unknown_exposure"] is True
    assert risk["missing_marks"] == [SYM_25000]
    assert disp.enter(_req("Ema", bar_ts=int(AT.timestamp()) + 60))["status"] == "halted"


def test_stale_and_non_positive_marks_trigger_unknown_exposure(tmp_path: Path) -> None:
    d = AT.date().isoformat()
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server, max_daily_loss=Decimal("500"))
    disp.enter(_req())
    disp.reconcile(d)

    now_ts = int(AT.timestamp()) + 120
    stale = disp.check_daily_loss(
        d,
        marks={SYM_25000: Decimal("109.00")},
        mark_timestamps={SYM_25000: now_ts - 30.0},
        now_ts=float(now_ts),
        max_mark_age_s=5.0,
    )
    assert stale["halted"] is True
    assert stale["reason"] == "UNKNOWN_EXPOSURE"
    assert stale["stale_marks"] == [SYM_25000]

    bad_zero = disp.check_daily_loss(d, marks={SYM_25000: Decimal("0")})
    assert bad_zero["halted"] is True
    assert bad_zero["reason"] == "UNKNOWN_EXPOSURE"
    assert bad_zero["missing_marks"] == [SYM_25000]


@pytest.mark.parametrize(
    "bad_reply",
    [
        {"status": "error", "message": "unavailable"},
        {"status": "success", "data": "not-a-list"},
        {"status": "success"},
        None,
    ],
)
def test_malformed_or_error_book_responses_fail_reconcile(tmp_path: Path, bad_reply) -> None:
    d = AT.date().isoformat()
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server)
    for method in ("orderbook", "tradebook", "positionbook"):
        setattr(disp.gateway, method, lambda r=bad_reply: r)
    rec = disp.reconcile(d)
    assert rec["ok"] is False
    assert rec["book_errors"]
    assert disp.enter(_req())["status"] == "halted"


def test_entry_rejects_late_bar_and_mismatched_session_date(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=False)
    disp = _make_dispatcher(tmp_path, server)

    late_1512 = disp.enter(_req(bar_ts=int(AT.replace(hour=15, minute=12).timestamp())))
    assert late_1512["status"] == "rejected_local"
    assert late_1512["reason"] == "outside_entry_window"

    at_1500 = disp.enter(_req(bar_ts=int(AT.replace(hour=15, minute=0).timestamp())))
    assert at_1500["status"] == "rejected_local"
    assert at_1500["reason"] == "outside_entry_window"

    wrong_day = disp.enter(_req(bar_ts=int(AT.replace(day=10).timestamp())))
    assert wrong_day["status"] == "rejected_local"
    assert wrong_day["reason"] == "session_date_mismatch"

    assert server.count_calls("/api/v1/placeorder") == 0


def test_unpriced_market_opt_in_cannot_bypass_capital_limit(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=False)
    disp = _make_dispatcher(tmp_path, server, capital=Decimal("100"))
    with pytest.raises(ValidationError, match="unpriced|price"):
        disp.enter(replace(_req(), pricetype="MARKET", price=None, allow_market=True))
    with pytest.raises(ValidationError, match="unpriced|price"):
        disp.enter(
            replace(
                _req(),
                pricetype="SL-M",
                price=None,
                trigger_price=Decimal("95.00"),
                allow_market=True,
            )
        )
    assert server.count_calls("/api/v1/placeorder") == 0
