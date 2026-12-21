"""Tests for OpenAlgo live feed normalization, JSONL session recording, reconnect backfill, and PaperEngine bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import pytest

from prism.backtest.portfolio import OrbStrategy
from prism.live.feed_transport import (
    FeedEvent,
    OpenAlgoFeedBridge,
    SessionRecorder,
    parse_openalgo_message,
)
from prism.live.paper_runner import PaperEngine
from tests.option2.test_direct_runner import (
    AT,
    EXPIRY,
    SYM_25000,
    FakeOpenAlgoServer,
    _make_dispatcher,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _ts(hour: int, minute: int, second: int = 0, day: str = "2026-03-09") -> float:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, minute, second, tzinfo=IST).timestamp()


def _make_paper(tmp_path: Path, *, exit_at: str = "15:05"):
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server, capital=Decimal("50000"), max_daily_loss=Decimal("5000"))
    orb = OrbStrategy("orb_nifty_1m", "NIFTY", "2026-03-10", exit_at=exit_at)
    paper = PaperEngine(orb, disp, expiry=EXPIRY, lot_size=65, max_quote_age_s=5.0, limit_slippage_ticks=2)
    assert paper.start(AT.date().isoformat())["ok"] is True
    return server, paper


def test_parse_openalgo_message_normalizes_iso_and_epoch_with_quote_fields() -> None:
    msg_quote = {
        "data": {
            "symbol": "NIFTY10MAR2625000CE",
            "exchange": "NFO",
            "ltp": 110.25,
            "bid": 110.00,
            "ask": 110.50,
            "volume": 650,
            "timestamp": "2026-03-09T04:01:05Z",
        }
    }
    ev = parse_openalgo_message(msg_quote, receipt_ts=_ts(9, 31, 6))
    assert isinstance(ev, FeedEvent)
    assert ev.symbol == SYM_25000
    assert ev.exchange == "NFO"
    assert ev.ltp == 110.25
    assert ev.bid == 110.00
    assert ev.ask == 110.50
    assert ev.volume == 650.0
    assert ev.ts == pytest.approx(_ts(9, 31, 5))
    assert ev.receipt_ts == pytest.approx(_ts(9, 31, 6))

    msg_ltp = {"symbol": "NIFTY", "exchange": "NSE_INDEX", "ltp": 25020.0, "timestamp": int(_ts(9, 30, 10))}
    ev2 = parse_openalgo_message(msg_ltp, receipt_ts=_ts(9, 30, 11))
    assert ev2.symbol == "NIFTY"
    assert ev2.bid is None and ev2.ask is None
    assert ev2.ltp == 25020.0


def test_paper_bridge_records_replayable_jsonl_and_handles_reconnect_backfill(tmp_path: Path) -> None:
    rec_path = tmp_path / "session.jsonl"
    recorder = SessionRecorder(rec_path)
    server, paper = _make_paper(tmp_path, exit_at="15:05")
    bridge = OpenAlgoFeedBridge(spot_symbol="NIFTY", engine=paper, recorder=recorder)

    bridge.begin_backfill()
    bridge.handle_message(
        {"symbol": "NIFTY", "exchange": "NSE_INDEX", "ltp": 25040.0, "timestamp": _ts(11, 0, 5)},
        receipt_ts=_ts(11, 0, 6),
    )
    start = int(_ts(9, 15))
    backfill = [
        {
            "ts": start + i * 60,
            "open": 25000.0 if i < 15 else 25040.0,
            "high": (25000.0 if i < 15 else 25040.0) + 2.0,
            "low": (25000.0 if i < 15 else 25040.0) - 2.0,
            "close": 25000.0 if i < 15 else 25040.0,
            "volume": 100.0,
        }
        for i in range(105)
    ]
    bf_report = bridge.finish_backfill(backfill, now_ts=_ts(11, 0, 10))
    assert bf_report["backfilled_bars"] == 105
    # Missed 09:30 breakout MUST NOT open a position or submit orders.
    assert server.count_calls("/api/v1/placeorder") == 0

    bridge.handle_message(
        {"symbol": "NIFTY", "exchange": "NSE_INDEX", "ltp": 25042.0, "timestamp": _ts(11, 1, 1)},
        receipt_ts=_ts(11, 1, 2),
    )
    recorder.close()
    lines = [json.loads(line) for line in rec_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 2
    assert len(lines[0]["backfill"]) == 105
    assert lines[1]["spot"]["ts"] == int(_ts(11, 0))
    assert server.count_calls("/api/v1/placeorder") == 0


def test_paper_bridge_rolls_option_bars_and_retired_shadow_cli(tmp_path: Path) -> None:
    rec_path = tmp_path / "full.jsonl"
    recorder = SessionRecorder(rec_path)
    server, paper = _make_paper(tmp_path, exit_at="09:35")
    bridge = OpenAlgoFeedBridge(spot_symbol="NIFTY", engine=paper, recorder=recorder)

    for i in range(23):
        minute = 15 + i
        c = 25000.0 if i < 15 else 25020.0 + (i - 15) * 2.0
        opt_px = 110.0 + max(0, i - 16) * 0.5
        bridge.handle_message(
            {
                "symbol": SYM_25000,
                "exchange": "NFO",
                "ltp": opt_px,
                "bid": opt_px - 0.5,
                "ask": opt_px + 0.5,
                "volume": 50,
                "timestamp": _ts(9, minute, 0),
            },
            receipt_ts=_ts(9, minute, 0),
        )
        bridge.handle_message(
            {
                "symbol": "NIFTY",
                "exchange": "NSE_INDEX",
                "ltp": c,
                "volume": 100,
                "timestamp": _ts(9, minute, 2),
            },
            receipt_ts=_ts(9, minute, 2),
        )

    recorder.close()
    assert server.count_calls("/api/v1/placeorder") >= 1
    assert server.count_calls("/api/v1/closeposition") == 0

    from prism.app import main

    replayed_out = tmp_path / "replayed.json"
    rc = main(
        [
            "shadow",
            "--config",
            str(Path(__file__).resolve().parents[2] / "config" / "strategies.yaml"),
            "--events-jsonl",
            str(rec_path),
            "--expiry",
            "2026-03-10",
            "--out",
            str(replayed_out),
        ]
    )
    assert rc == 2
    assert not replayed_out.exists()


def test_paper_bridge_handles_tick_and_independent_deadline(tmp_path: Path) -> None:
    server, paper = _make_paper(tmp_path, exit_at="15:05")
    bridge = OpenAlgoFeedBridge(spot_symbol="NIFTY", engine=paper)
    for i in range(17):
        minute = 15 + i
        c = 25000.0 if i < 15 else 25020.0
        bridge.handle_message(
            {
                "symbol": SYM_25000,
                "exchange": "NFO",
                "ltp": 110.0,
                "bid": 109.8,
                "ask": 110.0,
                "volume": 50,
                "timestamp": _ts(9, minute, 0),
            },
            receipt_ts=_ts(9, minute, 0),
        )
        bridge.handle_message(
            {
                "symbol": "NIFTY",
                "exchange": "NSE_INDEX",
                "ltp": c,
                "timestamp": _ts(9, minute, 0),
            },
            receipt_ts=_ts(9, minute, 0),
        )

    assert server.net_qty(SYM_25000) == 65
    bridge.handle_message(
        {
            "symbol": SYM_25000,
            "exchange": "NFO",
            "ltp": 112.0,
            "bid": 111.8,
            "ask": 112.2,
            "volume": 50,
            "timestamp": _ts(15, 5, 0),
        },
        receipt_ts=_ts(15, 5, 0),
    )
    dl = bridge.check_deadline(AT.date().isoformat(), now_ist=AT.replace(hour=15, minute=5))
    assert dl["status"] == "flat" or server.net_qty(SYM_25000) == 0
    assert server.count_calls("/api/v1/closeposition") == 0


@pytest.mark.parametrize("spot_first", [True, False])
def test_paper_backfill_order_independence(tmp_path: Path, spot_first: bool) -> None:
    path = tmp_path / "feed.jsonl"
    server, paper = _make_paper(tmp_path, exit_at="15:05")
    with SessionRecorder(path) as recorder:
        bridge = OpenAlgoFeedBridge(spot_symbol="NIFTY", engine=paper, recorder=recorder)
        bridge.begin_backfill()
        bridge.finish_backfill(
            [
                dict(ts=int(_ts(9, i)), open=25000.0, high=25002.0, low=24998.0, close=25000.0)
                for i in range(15, 30)
            ],
            now_ts=_ts(9, 30),
        )
        for i in range(30, 34):
            ts = _ts(9, i)
            spot = dict(symbol="NIFTY", exchange="NSE_INDEX", timestamp=ts, ltp=25020.0)
            option = dict(symbol=SYM_25000, exchange="NFO", timestamp=ts, ltp=110.0, volume=50, bid=109.8, ask=110.0)
            for event in ((spot, option) if spot_first else (option, spot)):
                bridge.handle_message(event, receipt_ts=ts)
    # With spot_first=True no quote has arrived at bar close yet, so PaperEngine causally skips;
    # with spot_first=False the quote arrived first and PaperEngine enters 65.
    assert server.net_qty(SYM_25000) == (0 if spot_first else 65)
    assert server.count_calls("/api/v1/closeposition") == 0
