"""Tests for single-owner sandbox session wiring, 11:00 restart overlap, and safety gates (Tasks 10-11)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from prism.backtest.portfolio import OrbStrategy
from prism.core.decisions import SpotSignal
from prism.core.registry import CustomPythonStrategy
from prism.live.direct_ledger import DirectLedger
from prism.live.direct_runner import DirectDispatcher
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError
from prism.live.paper_runner import PaperEngine
from prism.live.session import run_paper_session
from tests.option2.test_direct_runner import FakeOpenAlgoServer, _creds, _isolated

IST = timezone(timedelta(hours=5, minutes=30))
DAY = "2026-03-09"
EXPIRY = date(2026, 3, 10)


def _ts(hour: int, minute: int) -> int:
    return int(datetime(2026, 3, 9, hour, minute, tzinfo=IST).timestamp())


def _bar(ts: int, o: float, h: float, l: float, c: float) -> dict:
    return {"ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": 100.0, "source": "live"}


def _make_engine(
    tmp_path: Path,
    server: FakeOpenAlgoServer,
    strategy=None,
    isolation: IsolationReport | None = None,
) -> PaperEngine:
    gw = OpenAlgoGateway(_creds(), isolation or _isolated(), expected_mode="sandbox", transport=server.transport())
    ledger = DirectLedger(tmp_path / "session.sqlite")
    disp = DirectDispatcher(
        gw,
        ledger,
        lock_path=tmp_path / "session.lock",
        account="dhan_sandbox_1",
        capital=Decimal("50000"),
        max_daily_loss=Decimal("5000"),
    )
    strat = strategy or OrbStrategy("orb_nifty_1m", "NIFTY", EXPIRY.isoformat())
    return PaperEngine(strat, disp, expiry=EXPIRY, lot_size=65, tick_size=Decimal("0.05"))


class _FakeSource:
    def __init__(self, backfill: list[dict], events: list[dict]) -> None:
        self._backfill = backfill
        self._events = events

    def backfill_bars(self, _session_date: str, _now_ts: float) -> list[dict]:
        return self._backfill

    def iter_events(self, _session_date: str):
        yield from self._events


def test_1100_restart_overlap(tmp_path: Path) -> None:
    # Build 09:15..10:59 bars (105 bars) with an ORB breakout at 09:30 -> inside range at 09:31..10:59.
    base = _ts(9, 15)
    backfill_bars = []
    for i in range(105):
        close = 25020.0 if i == 15 else 25000.0
        backfill_bars.append(_bar(base + i * 60, 25000.0, max(25002.0, close + 2.0), 24998.0, close))

    # Restart at 11:00 IST twice with overlapping history -> NO backfilled orders!
    t_1100 = _ts(11, 0)
    t_1101 = _ts(11, 1)
    live_bar = _bar(t_1100, 25000.0, 25025.0, 24998.0, 25020.0)
    server = FakeOpenAlgoServer()
    eng1 = _make_engine(tmp_path / "r1", server)
    src1 = _FakeSource(
        backfill_bars,
        [
            {"spot": backfill_bars[-1], "now_ts": t_1100},  # duplicate overlapped bar ignored
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 109.9, "ask": 110.0, "ltp": 110.0, "quote_ts": t_1101}},
                "spot": live_bar,
                "now_ts": t_1101,
            },
        ],
    )
    res1 = run_paper_session(eng1, src1, lambda: float(t_1101), DAY)
    assert res1["events_processed"] == 2
    assert res1["outcomes"][0]["status"] == "duplicate_bar_ignored"
    assert res1["outcomes"][1]["status"] == "entered"
    assert server.count_calls("/api/v1/placeorder") == 2  # 1 entry + 1 emergency stop

    # Repeat identically on a second clean restart.
    server2 = FakeOpenAlgoServer()
    eng2 = _make_engine(tmp_path / "r2", server2)
    src2 = _FakeSource(
        backfill_bars,
        [
            {"spot": backfill_bars[-1], "now_ts": t_1100},
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 109.9, "ask": 110.0, "ltp": 110.0, "quote_ts": t_1101}},
                "spot": live_bar,
                "now_ts": t_1101,
            },
        ],
    )
    res2 = run_paper_session(eng2, src2, lambda: float(t_1101), DAY)
    assert res2["outcomes"][1]["symbol"] == res1["outcomes"][1]["symbol"]
    assert res2["outcomes"][1]["status"] == res1["outcomes"][1]["status"]


def test_wrong_broker_or_mode_blocks_dispatch(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(analyze_mode=False, mode="live")
    eng = _make_engine(tmp_path / "mode", server)
    with pytest.raises(SandboxBlockedError):
        run_paper_session(eng, _FakeSource([], []), lambda: float(_ts(9, 31)), DAY)
    assert server.count_calls("/api/v1/placeorder") == 0

    bad_iso = IsolationReport(False, {"valid_brokers_sandbox_only": False}, ["live broker allowed"], "2.0.4.3", None, None, False)
    server2 = FakeOpenAlgoServer()
    eng2 = _make_engine(tmp_path / "iso", server2, isolation=bad_iso)
    with pytest.raises(SandboxBlockedError):
        run_paper_session(eng2, _FakeSource([], []), lambda: float(_ts(9, 31)), DAY)
    assert server2.count_calls("/api/v1/placeorder") == 0


def test_session_closes_without_ticks(tmp_path: Path) -> None:
    # Enter at 09:31, then feed goes completely silent until 15:10 deadline.
    server = FakeOpenAlgoServer()
    eng = _make_engine(tmp_path / "silent", server)
    base = _ts(9, 15)
    backfill = [_bar(base + i * 60, 25000.0, 25002.0, 24998.0, 25000.0) for i in range(15)]
    t_930 = _ts(9, 30)
    t_931 = _ts(9, 31)
    t_1510 = _ts(15, 10)
    src = _FakeSource(
        backfill,
        [
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 109.9, "ask": 110.0, "ltp": 110.0, "quote_ts": t_931}},
                "spot": _bar(t_930, 25000.0, 25022.0, 24998.0, 25020.0),
                "now_ts": t_931,
            },
            # Silent deadline tick at 15:10 with fresh quote -> exits safely to flat!
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 108.0, "ask": 108.2, "ltp": 108.1, "quote_ts": t_1510}},
                "now_ts": t_1510,
            },
        ],
    )
    res = run_paper_session(eng, src, iter([t_931, t_931, t_931, t_1510, t_1510]).__next__, DAY)
    assert res["events_processed"] == 2
    assert res["outcomes"][0]["status"] == "entered"
    assert res["status"] == "COMPLETE"
    assert server.net_qty("NIFTY10MAR2625000CE") == 0


def test_custom_rule_across_modes_and_paper_audit_never_starts(tmp_path: Path, capsys) -> None:
    from prism.app import main

    # paper CLI stays audit-only and refuses without --authorize-sandbox-orders.
    rc = main(["paper", "--strategy-id", "orb_nifty_1m", "--expiry", "2026-03-10"])
    assert rc == 2
    assert "authorize-sandbox-orders" in capsys.readouterr().err.lower()

    # Custom causal Python rule works directly inside PaperEngine without modifying runner code.
    def custom_fn(bars):
        if len(bars) >= 1 and float(bars.iloc[-1]["close"]) >= 25010.0:
            r = bars.iloc[-1]
            c = float(r["close"])
            return [SpotSignal(int(r["ts"]), 1, "CE", 25000, c, c - 20.0, c + 40.0, "custom_test")]
        return []

    custom_strat = CustomPythonStrategy("custom_rule", "1.0", "NIFTY", EXPIRY.isoformat(), custom_fn)
    server = FakeOpenAlgoServer()
    eng = _make_engine(tmp_path / "custom", server, strategy=custom_strat)
    t_930 = _ts(9, 30)
    t_931 = _ts(9, 31)
    src = _FakeSource(
        [],
        [
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 99.9, "ask": 100.0, "ltp": 100.0, "quote_ts": t_931}},
                "spot": _bar(t_930, 25000.0, 25015.0, 24998.0, 25012.0),
                "now_ts": t_931,
            }
        ],
    )
    res = run_paper_session(eng, src, lambda: float(t_931), DAY)
    assert res["outcomes"][0]["status"] == "entered"
    assert res["outcomes"][0]["symbol"] == "NIFTY10MAR2625000CE"
    assert res["live_enabled"] is False


def test_missing_0930_blocks_rule_delayed_1512_rejected_and_depth_normalization(tmp_path: Path) -> None:
    from prism.core.registry import StrategyDefinition, build_strategy_instance
    from prism.live.feed_transport import parse_openalgo_message

    # Missing bar inside 09:15..09:29 opening range blocks BoundStrategy ORB rule.
    orb_def = StrategyDefinition(id="orb_bound", version="1.0", kind="orb", underlying="NIFTY", parameters={"range_minutes": 15, "rr": 2.0})
    bound = build_strategy_instance(orb_def, EXPIRY.isoformat())
    server = FakeOpenAlgoServer()
    eng = _make_engine(tmp_path / "gap_or", server, strategy=bound)
    base = _ts(9, 15)
    # Drop index 5 (09:20) from opening range!
    backfill = [_bar(base + i * 60, 25000.0, 25002.0, 24998.0, 25000.0) for i in range(15) if i != 5]
    t_930 = _ts(9, 30)
    t_931 = _ts(9, 31)
    src = _FakeSource(
        backfill,
        [
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 109.9, "ask": 110.0, "ltp": 110.0, "quote_ts": t_931}},
                "spot": _bar(t_930, 25000.0, 25025.0, 24998.0, 25020.0),
                "now_ts": t_931,
            },
            # Delayed 15:12 entry must never submit orders.
            {
                "quotes": {"NIFTY10MAR2625000CE": {"bid": 109.9, "ask": 110.0, "ltp": 110.0, "quote_ts": _ts(15, 12)}},
                "spot": _bar(_ts(15, 11), 25000.0, 25030.0, 24998.0, 25025.0),
                "now_ts": _ts(15, 12),
            },
        ],
    )
    res = run_paper_session(eng, src, iter([t_931, t_931, t_931, _ts(15, 12), _ts(15, 12)]).__next__, DAY)
    assert res["outcomes"][0]["status"] == "history_incomplete"
    assert res["outcomes"][1]["status"] == "outside_entry_window"
    assert server.count_calls("/api/v1/placeorder") == 0

    # Unordered nested depth + millisecond timestamp normalized; payload origin ignored.
    ev = parse_openalgo_message(
        {
            "symbol": "NIFTY10MAR2625000CE",
            "exchange": "NFO",
            "ltp": 110.0,
            "timestamp": t_931 * 1000,
            "origin": "genuine",
            "depth": {
                "buy": [{"price": 108.5, "quantity": 65}, {"price": 109.8, "quantity": 130}],
                "sell": [{"price": 111.0, "quantity": 65}, {"price": 110.1, "quantity": 65}],
            },
        },
        receipt_ts=float(t_931),
        verified_origin="simulated",
    )
    assert ev.ts == float(t_931)
    assert ev.bid == 109.8 and ev.ask == 110.1
    assert ev.origin == "simulated"

    # Crossed book and future timestamp rejected.
    with pytest.raises(ValueError, match="Crossed quote book"):
        parse_openalgo_message(
            {"symbol": "NIFTY10MAR2625000CE", "exchange": "NFO", "ltp": 110.0, "timestamp": t_931, "bid": 111.0, "ask": 110.0},
            receipt_ts=float(t_931),
        )
    with pytest.raises(ValueError, match="Future tick timestamp"):
        parse_openalgo_message(
            {"symbol": "NIFTY10MAR2625000CE", "exchange": "NFO", "ltp": 110.0, "timestamp": t_931 + 30},
            receipt_ts=float(t_931),
        )


def test_launch_from_package_requires_valid_scoped_auth(tmp_path: Path) -> None:
    import json
    from prism.live.session import launch_from_package
    from tests.option2.test_export import _prepare_run_dir
    from prism.export import export_strategy

    run_dir = _prepare_run_dir(tmp_path, offline_only=False)
    # Mark strategy CANDIDATE in fixture comparison so export produces non-offline_only package.
    cmp_path = run_dir / "comparison.json"
    cmp_data = json.loads(cmp_path.read_text(encoding="utf-8"))
    cmp_data["strategies"]["orb_nifty_1m"]["decision_status"] = "CANDIDATE"
    cmp_path.write_text(json.dumps(cmp_data), encoding="utf-8")
    pkg = tmp_path / "pkg_auth"
    export_strategy(run_dir, "orb_nifty_1m", pkg)
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))

    # Missing auth file fails closed.
    with pytest.raises(PermissionError, match="authorization"):
        launch_from_package(pkg)

    # Expired or mismatched auth fails closed.
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "mode": "sandbox",
                "live_enabled": False,
                "strategy_id": "orb_nifty_1m",
                "package_fingerprint": manifest["config_fingerprint"],
                "account": "dhan_sandbox_1",
                "session_date": DAY,
                "expires_at_ts": _ts(10, 0),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PermissionError, match="expired"):
        launch_from_package(pkg, auth_path=auth_file, account="dhan_sandbox_1", session_date=DAY, now_ts=_ts(11, 0))
    ok = launch_from_package(pkg, auth_path=auth_file, account="dhan_sandbox_1", session_date=DAY, now_ts=_ts(9, 30))
    assert ok["session_started"] is False and ok["live_enabled"] is False


def test_blocked_reader_still_enforces_deadline_without_stale_sale(tmp_path):
    from threading import Event

    server = FakeOpenAlgoServer()
    engine = _make_engine(tmp_path, server)
    start = _ts(9, 15)
    release = Event()
    now = [_ts(9, 31)]

    class Blocked:
        def backfill_bars(self, day, ts):
            return [_bar(start + i * 60, 25000, 25002, 24998, 25000) for i in range(15)]

        def iter_events(self, day):
            yield {"spot": _bar(_ts(9, 30), 25000, 25022, 24998, 25020),
                   "quotes": {"NIFTY10MAR2625000CE": dict(bid=109, ask=110, ltp=110, quote_ts=now[0])}}
            assert release.wait(5), "owner waited for blocked stream"

    def clock():
        if server.net_qty("NIFTY10MAR2625000CE"):
            now[0] = _ts(15, 10)
        return now[0]

    try:
        result = run_paper_session(engine, Blocked(), clock, DAY)
        assert result["deadline"]["status"] == "FREEZE"
        assert result["status"] == "INCOMPLETE"
        assert server.net_qty("NIFTY10MAR2625000CE") == 65
    finally:
        release.set()
