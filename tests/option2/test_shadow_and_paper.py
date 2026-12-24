"""Tests for pure-core isolation, independent replay, and single-strategy sandbox PaperEngine."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from prism.backtest.portfolio import EmaBreakoutStrategy, OrbStrategy, run_independent_backtests
from prism.live.paper_runner import PaperEngine
from tests.option2.test_direct_runner import (
    AT,
    EXPIRY,
    SYM_25000,
    FakeOpenAlgoServer,
    _make_dispatcher,
)

IST = timezone(timedelta(hours=5, minutes=30))
SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "prism"


def _bar_ts(hour: int, minute: int, day: str = "2026-03-09") -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour, minute, tzinfo=IST).timestamp())


def _spot_bar(ts: int, o: float, h: float, lo: float, c: float) -> dict:
    return {"ts": ts, "open": o, "high": h, "low": lo, "close": c, "volume": 100.0}


def test_core_and_reporting_have_zero_order_or_network_imports() -> None:
    forbidden = {"httpx", "requests", "openalgo", "oa", "direct_runner", "direct_ledger", "batch_runner", "shadow_runner"}
    checked = [
        SRC_ROOT / "core" / "context.py",
        SRC_ROOT / "core" / "decisions.py",
        SRC_ROOT / "core" / "ema.py",
        SRC_ROOT / "core" / "orb.py",
        SRC_ROOT / "core" / "registry.py",
        SRC_ROOT / "core" / "strike.py",
        SRC_ROOT / "backtest" / "reporting.py",
    ]
    for path in checked:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert not any(tok in a.name for tok in forbidden), f"Forbidden import {a.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not any(tok in node.module for tok in forbidden), f"Forbidden import {node.module} in {path.name}"


def test_independent_replay_runs_orb_and_ema_with_isolated_balances() -> None:
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:40")
    ema = EmaBreakoutStrategy("ema", "NIFTY", "2026-03-10", fast=3, slow=7, exit_at="09:40")

    start = _bar_ts(9, 15)
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(12)]
    spot_rows = []
    opt_rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        ts = start + i * 60
        spot_rows.append(_spot_bar(ts, prev, max(prev, c) + 2.0, min(prev, c) - 2.0, c))
        for strike, base_px in ((25000.0, 110.0), (25050.0, 90.0)):
            px = base_px + (i - 16) * 0.5
            opt_rows.append(
                {
                    "ts": ts,
                    "underlying": "NIFTY",
                    "expiry": "2026-03-10",
                    "open": px,
                    "high": px + 2.0,
                    "low": max(0.05, px - 2.0),
                    "close": px,
                    "volume": 50.0,
                    "strike": strike,
                    "opt_type": "CE",
                    "fill_source": "REAL",
                    "estimated": False,
                }
            )
        prev = c

    results = run_independent_backtests(
        pd.DataFrame(spot_rows),
        pd.DataFrame(opt_rows),
        [orb, ema],
        capital=50000.0,
        slippage_ticks=0,
    )
    assert set(results.keys()) == {"orb", "ema"}
    assert len(results["orb"].all_trades) == 1
    assert len(results["ema"].all_trades) >= 1
    for name in ("orb", "ema"):
        srep = results[name]
        assert srep.opening_wealth == 50000.0
        assert srep.unresolved_positions == []
        assert srep.daily_reconciliation[0]["residual"] == 0.0


def test_paper_late_start_1100_skips_missed_0930_signal(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10")
    paper = PaperEngine(orb, disp, expiry=EXPIRY, lot_size=65)
    assert paper.start(AT.date().isoformat())["ok"] is True

    start = _bar_ts(9, 15)
    # 09:15..10:59 contains a big breakout at 09:30!
    backfill = []
    for i in range(105):
        c = 25000.0 if i < 15 else 25040.0
        backfill.append(_spot_bar(start + i * 60, c, c + 2.0, c - 2.0, c))
    paper.backfill_spot(backfill, now_ts=_bar_ts(11, 0) + 5)

    ts_1100 = _bar_ts(11, 0)
    paper.on_option_quote(SYM_25000, bid=119.8, ask=120.0, ltp=119.9, quote_ts=ts_1100 + 60)
    res = paper.on_spot_bar(_spot_bar(ts_1100, 25040.0, 25042.0, 25038.0, 25040.0), now_ts=ts_1100 + 60)
    assert res["status"] == "no_signal"
    assert server.count_calls("/api/v1/placeorder") == 0


def test_paper_stale_quote_blocks_new_entry(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    orb = OrbStrategy("orb", "NIFTY", "2026-03-10", exit_at="09:40")
    paper = PaperEngine(orb, disp, expiry=EXPIRY, lot_size=65, max_quote_age_s=5.0)
    assert paper.start(AT.date().isoformat())["ok"] is True

    start = _bar_ts(9, 15)
    res = None
    for i in range(16):
        c = 25000.0 if i < 15 else 25020.0
        ts = start + i * 60
        if i == 15:
            # Quote is 60s old > 5s limit -> blocked!
            paper.on_option_quote(SYM_25000, bid=109.5, ask=110.5, ltp=110.0, quote_ts=ts)
        res = paper.on_spot_bar(_spot_bar(ts, c, c + 2.0, c - 2.0, c), now_ts=ts + 60)

    assert res is not None and res["status"] == "skipped_stale_or_missing_quote"
    assert server.count_calls("/api/v1/placeorder") == 0


def test_paper_processes_only_new_completed_history_api_bars(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    dispatcher = _make_dispatcher(tmp_path, server)
    strategy = OrbStrategy("orb", "NIFTY", "2026-03-10")
    quote_requests = []

    def quote_provider(symbol, now_ts):
        quote_requests.append((symbol, now_ts))
        return {"bid": 109.8, "ask": 110.0, "ltp": 109.9, "quote_ts": now_ts}

    paper = PaperEngine(
        strategy,
        dispatcher,
        expiry=EXPIRY,
        lot_size=65,
        quote_provider=quote_provider,
    )
    day = AT.date().isoformat()
    assert paper.start(day)["ok"]

    start = _bar_ts(9, 15)
    backfill = [_spot_bar(start + i * 60, 25000, 25002, 24998, 25000) for i in range(15)]
    breakout_ts = start + 15 * 60
    ready = breakout_ts + 62
    paper.backfill_spot(backfill, now_ts=ready)

    result = paper.on_spot_bar(
        dict(_spot_bar(breakout_ts, 25000, 25022, 24998, 25020), source="history_api"),
        now_ts=ready,
    )
    assert result["status"] == "entered"
    assert quote_requests == [(SYM_25000, ready)]
    assert server.count_calls("/api/v1/placeorder") == 2
    assert paper.on_spot_bar(
        dict(_spot_bar(breakout_ts, 25000, 25022, 24998, 25020), source="history_api"),
        now_ts=ready,
    )["status"] == "duplicate_bar_ignored"
    assert paper.on_spot_bar(
        dict(_spot_bar(breakout_ts + 60, 25020, 25022, 25018, 25020), source="history_api"),
        now_ts=breakout_ts + 60 + 59,
    )["status"] == "incomplete_bar"
    assert server.count_calls("/api/v1/placeorder") == 2


def test_paper_engine_single_strategy_lifecycle_and_independent_deadline(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server, capital=Decimal("50000"), max_daily_loss=Decimal("5000"))
    orb = OrbStrategy("Orb", "NIFTY", "2026-03-10", exit_at="15:05")
    paper = PaperEngine(
        orb,
        disp,
        expiry=EXPIRY,
        lot_size=65,
        max_quote_age_s=5.0,
        limit_slippage_ticks=2,
        emergency_stop_pct=0.25,
    )
    d = AT.date().isoformat()
    assert paper.start(d)["ok"] is True

    start = _bar_ts(9, 15)
    for i in range(16):
        c = 25000.0 if i < 15 else 25020.0
        ts = start + i * 60
        if i == 15:
            paper.on_option_quote(SYM_25000, bid=109.80, ask=110.00, ltp=109.90, quote_ts=ts + 60)
        paper.on_spot_bar(_spot_bar(ts, c, c + 2.0, c - 2.0, c), now_ts=ts + 60)

    assert server.net_qty(SYM_25000) == 65
    place_calls = [b for p, b in server.http_log if p == "/api/v1/placeorder"]
    assert place_calls[0]["symbol"] == SYM_25000
    assert place_calls[0]["pricetype"] == "LIMIT"
    assert place_calls[0]["price"] == pytest.approx(110.10)
    assert any(o["pricetype"] == "SL" and o["quantity"] == 65 for o in server.orders.values())

    paper.on_option_quote(SYM_25000, bid=112.00, ask=112.20, ltp=112.10, quote_ts=int(AT.replace(hour=15, minute=5).timestamp()))
    dl = paper.tick_deadline(d, now_ist=AT.replace(hour=15, minute=5))
    assert dl["status"] == "flat" or server.net_qty(SYM_25000) == 0
    eod = paper.end_of_day_summary(d)
    assert eod["status"] == "COMPLETE"
    assert eod["unresolved_owners"] == []
    assert server.count_calls("/api/v1/closeposition") == 0


@pytest.mark.parametrize("late", [False, True])
def test_delayed_paper_fill_and_stale_signal(tmp_path, late):
    server = FakeOpenAlgoServer(auto_fill=False)
    dispatcher = _make_dispatcher(tmp_path, server)
    strategy = OrbStrategy("orb", "NIFTY", "2026-03-10")
    paper = PaperEngine(strategy, dispatcher, expiry=EXPIRY, lot_size=65)
    day = AT.date().isoformat()
    assert paper.start(day)["ok"]
    for i in range(16):
        ts = _bar_ts(9, 15) + 60 * i
        c = 25020 if i == 15 else 25000
        now = _bar_ts(15, 12) if late and i == 15 else ts + 60
        paper.on_option_quote(SYM_25000, bid=109.8, ask=110, ltp=110, quote_ts=now)
        result = paper.on_spot_bar(_spot_bar(ts, c, c + 2, c - 2, c), now_ts=now)
    if late:
        assert not server.orders
        return
    assert result["status"] == "pending_entry"
    server.inject_fill(result["entry"]["order_id"], 65)
    paper.on_option_quote(SYM_25000, bid=109.8, ask=110, ltp=110, quote_ts=ts + 120)
    paper.on_spot_bar(_spot_bar(ts + 60, c, c + 2, c - 2, c), now_ts=ts + 120)
    assert any(o["pricetype"] == "SL" and o["quantity"] == 65 for o in server.orders.values())
    restart = PaperEngine(strategy, dispatcher, expiry=EXPIRY, lot_size=65)
    assert not restart.start(day)["ok"]
