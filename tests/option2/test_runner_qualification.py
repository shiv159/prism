"""Offline Gate 4A qualification tests (Q01-Q11) for run_strategy_session."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from prism.live.rms_client import RmsClient
from prism.live.runner import (
    _compute_realized_net_pnl_paise,
    run_strategy_session,
)
from prism.live.state import SessionStateStore

IST = timezone(timedelta(hours=5, minutes=30))
REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / "config" / "strategies.yaml"


def _ts(hour: int, minute: int, second: int = 0, day: str = "2026-03-09") -> float:
    y, m, d = map(int, day.split("-"))
    return datetime(y, m, d, hour, minute, second, tzinfo=IST).timestamp()


def _make_spot_history(minutes: int = 15, day: str = "2026-03-09", close: float = 25000.0) -> pd.DataFrame:
    start = int(_ts(9, 15, 0, day))
    idx = pd.to_datetime([start + i * 60 for i in range(minutes)], unit="s", utc=True).tz_convert("Asia/Kolkata")
    return pd.DataFrame(
        {
            "open": [close] * minutes,
            "high": [close + 2.0] * minutes,
            "low": [close - 2.0] * minutes,
            "close": [close] * minutes,
            "volume": [100.0] * minutes,
        },
        index=idx,
    )


def _rms_status(sid: int, opt_type: str, *, mode: str = "sandbox", status: str = "idle", active_run_id: int | None = None, sl_pct: float = 20.0, tgt_pct: float = 40.0, overall_sl: float = 2400.0) -> dict[str, Any]:
    return {
        "strategy_id": sid,
        "mode": mode,
        "status": status,
        "active_run_id": active_run_id,
        "live_enabled": False,
        "schedule_enabled": False,
        "external_trigger_enabled": False,
        "underlying": "NIFTY",
        "exchange": "NFO",
        "product": "MIS",
        "exit_time": "15:05",
        "overall_sl_mtm": overall_sl,
        "trailing_enabled": False,
        "reentry_enabled": False,
        "legs": [
            {
                "action": "BUY",
                "option_type": opt_type,
                "expiry_policy": "nearest",
                "offset": "ATM",
                "lots": 1,
                "sl_pct": sl_pct,
                "target_pct": tgt_pct,
            }
        ],
    }


class _FakeVenue:
    def __init__(self, *, ce_id: int = 10, pe_id: int = 11, expiry: str = "2026-03-10") -> None:
        self.ce_id = ce_id
        self.pe_id = pe_id
        self.expiry = expiry
        self.status_map = {
            ce_id: _rms_status(ce_id, "CE"),
            pe_id: _rms_status(pe_id, "PE"),
        }
        self.runs: dict[int, list[dict[str, Any]]] = {ce_id: [], pe_id: []}
        self.orders: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.positions: list[dict[str, Any]] = []
        self.starts: list[int] = []
        self.stops: list[int] = []
        self.fail_start_mode: str | None = None
        self.fail_status: bool = False
        self.next_run_id = 500
        self.start_strike = 25000
        self.start_expiry = expiry
        self.start_qty = 65
        self.auto_flat_at_1505 = True
        self.start_side_override: str | None = None

    def transport(self) -> httpx.MockTransport:
        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            body = json.loads(req.content.decode("utf-8"))
            if path == "/api/v1/strategy/status":
                if self.fail_status:
                    return httpx.Response(500, json={"status": "error", "message": "boom"})
                sid = int(body["strategy_id"])
                return httpx.Response(200, json={"status": "success", "data": self.status_map[sid]})
            if path == "/api/v1/strategy/runs":
                sid = int(body["strategy_id"])
                return httpx.Response(200, json={"status": "success", "data": {"runs": self.runs[sid], "has_more": False}})
            if path == "/api/v1/strategy/orders":
                sid = int(body["strategy_id"])
                rid = int(body["run_id"])
                return httpx.Response(200, json={"status": "success", "data": {"orders": self.orders.get((sid, rid), [])}})
            if path == "/api/v1/strategy/events":
                return httpx.Response(200, json={"status": "success", "data": {"events": [], "has_more": False}})
            if path == "/api/v1/positionbook":
                return httpx.Response(200, json={"status": "success", "data": self.positions})
            if path == "/api/v1/strategy/start":
                sid = int(body["strategy_id"])
                if self.fail_start_mode == "timeout":
                    raise httpx.ReadTimeout("timeout", request=req)
                if self.fail_start_mode == "500":
                    return httpx.Response(500, json={"status": "error", "message": "server error"})
                self.starts.append(sid)
                self.next_run_id += 1
                rid = self.next_run_id
                side = self.start_side_override or self.status_map[sid]["legs"][0]["option_type"]
                exp_dt = date.fromisoformat(self.start_expiry)
                sym = f"NIFTY{exp_dt:%d%b%y}{self.start_strike}{side}".upper()
                self.status_map[sid]["status"] = "running"
                self.status_map[sid]["active_run_id"] = rid
                run_obj = {
                    "run_id": rid,
                    "mode": "sandbox",
                    "status": "active",
                    "started_at": "2026-03-09T04:01:00Z",
                    "legs": [
                        {
                            "symbol": sym,
                            "expiry": self.start_expiry,
                            "strike": self.start_strike,
                            "option_type": side,
                            "action": "BUY",
                            "product": "MIS",
                            "quantity": self.start_qty,
                        }
                    ],
                }
                self.runs[sid].append(run_obj)
                self.orders[(sid, rid)] = [
                    {"order_id": f"b-{rid}", "symbol": sym, "product": "MIS", "action": "BUY", "status": "COMPLETE", "quantity": self.start_qty, "filled_quantity": self.start_qty, "average_price": 100.0},
                ]
                if self.auto_flat_at_1505:
                    self.orders[(sid, rid)].append(
                        {"order_id": f"s-{rid}", "symbol": sym, "product": "MIS", "action": "SELL", "status": "COMPLETE", "quantity": self.start_qty, "filled_quantity": self.start_qty, "average_price": 110.0}
                    )
                    self.status_map[sid]["status"] = "idle"
                    self.status_map[sid]["active_run_id"] = None
                    self.positions = []
                else:
                    self.positions = [{"symbol": sym, "product": "MIS", "quantity": self.start_qty}]
                return httpx.Response(200, json={"status": "success", "data": run_obj})
            if path == "/api/v1/strategy/stop":
                sid = int(body["strategy_id"])
                self.stops.append(sid)
                self.status_map[sid]["status"] = "idle"
                self.status_map[sid]["active_run_id"] = None
                return httpx.Response(200, json={"status": "success", "data": {"stopped": True}})
            raise AssertionError(f"unexpected path {path}")

        return httpx.MockTransport(handler)


def _client_for(venue: _FakeVenue) -> RmsClient:
    return RmsClient(
        host="http://127.0.0.1:5000",
        api_key="CANARY_SECRET_KEY_999",
        timeout_seconds=1.0,
        transport=venue.transport(),
    )


def test_q01_q02_history_overlap_live_closes_and_artifacts_redacted(tmp_path: Path) -> None:
    venue = _FakeVenue()
    alerts: list[str] = []
    # History 09:15..09:29 (15 bars forming ORB range 24998..25002).
    hist = _make_spot_history(15, close=25000.0)
    # Buffered tick overlaps 09:29, live ticks close 09:30 (breakout UP -> 1 CE start!) and 09:31 (still inside -> 0 extra starts).
    events = [
        {"kind": "tick", "ts": _ts(9, 29, 40), "price": 25000.0, "now_ts": _ts(9, 29, 41)},
        {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 11)},
        {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25018.0, "now_ts": _ts(9, 31, 1)},  # closes 09:30 breakout!
        {"kind": "tick", "ts": _ts(9, 32, 1), "price": 25016.0, "now_ts": _ts(9, 32, 1)},  # closes 09:31
    ]
    # Emit contiguous ticks from 09:33 through 15:05 (no artificial gap/silence).
    t_cur = int(_ts(9, 33, 1))
    t_end = int(_ts(15, 5, 1))
    while t_cur <= t_end:
        events.append({"kind": "tick", "ts": float(t_cur), "price": 25016.0, "now_ts": float(t_cur)})
        t_cur += 60
    events.append({"kind": "timer", "now_ts": _ts(15, 10, 0)})
    data_dir = tmp_path / "data"
    rc = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=data_dir,
        rms_client=_client_for(venue),
        history_frame=hist,
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 2),
        expected_expiry=date(2026, 3, 10),
        alert_fn=alerts.append,
    )
    assert rc == 0
    assert venue.starts == [10]  # Exactly 1 CE start across history overlap + repeated live closes!

    # Verify required session artifacts exist and redact secrets.
    session_dirs = list((data_dir / "sessions").iterdir())
    assert len(session_dirs) == 1
    sdir = session_dirs[0]
    for fname in (
        "recorded_spot_1m.csv",
        "session_audit.jsonl",
        "qualification.json",
    ):
        fp = sdir / fname
        assert fp.is_file(), f"missing {fname}"
        assert "CANARY_SECRET_KEY_999" not in fp.read_text(encoding="utf-8")

    qual = json.loads((sdir / "qualification.json").read_text(encoding="utf-8"))
    assert {p.name for p in sdir.iterdir()} == {"recorded_spot_1m.csv", "session_audit.jsonl", "qualification.json"}
    assert qual["scope"] == "prism_signals_and_budget"
    assert qual["passed"] is True
    assert qual["live_enabled"] is False


def test_q03_wrong_mode_swapped_ids_and_changed_config_zero_starts(tmp_path: Path) -> None:
    # Live mode argument refused immediately.
    rc_live = run_strategy_session(CONFIG_PATH, "orb_nifty_1m", 10, 11, mode="live", data_dir=tmp_path / "d0")
    assert rc_live == 2

    # Swapped CE/PE configs cause zero starts/stops and exit 2.
    venue_swap = _FakeVenue()
    venue_swap.status_map[10] = _rms_status(10, "PE")
    venue_swap.status_map[11] = _rms_status(11, "CE")
    rc_swap = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "d1",
        rms_client=_client_for(venue_swap),
        history_frame=_make_spot_history(15),
        events=[],
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert rc_swap == 2
    assert venue_swap.starts == [] and venue_swap.stops == []

    # Changed SL% config causes zero starts/stops.
    venue_cfg = _FakeVenue()
    venue_cfg.status_map[10] = _rms_status(10, "CE", sl_pct=35.0)
    rc_cfg = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "d2",
        rms_client=_client_for(venue_cfg),
        history_frame=_make_spot_history(15),
        events=[],
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert rc_cfg == 2
    assert venue_cfg.starts == [] and venue_cfg.stops == []


def test_q04_q05_open_run_is_left_to_rms_without_resubmission(tmp_path: Path) -> None:
    # Q04: An open run stays with RMS even when the resolved strike differs.
    venue = _FakeVenue()
    venue.start_strike = 25100
    venue.auto_flat_at_1505 = False
    alerts: list[str] = []
    data_dir = tmp_path / "q04"
    events = [
        {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
        {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25020.0, "now_ts": _ts(9, 31, 1)},
        {"kind": "timer", "now_ts": _ts(15, 10, 0)},
    ]
    rc = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=data_dir,
        rms_client=_client_for(venue),
        history_frame=_make_spot_history(15),
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
        alert_fn=alerts.append,
    )
    assert rc == 2
    assert venue.starts == [10]
    assert venue.stops == []
    assert len(alerts) >= 1

    # Q05: Restarting against same data_dir restores halt & counts without resubmitting!
    rc2 = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=data_dir,
        rms_client=_client_for(venue),
        history_frame=_make_spot_history(15),
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 31, 2),
        expected_expiry=date(2026, 3, 10),
        alert_fn=alerts.append,
    )
    assert rc2 == 2
    assert venue.starts == [10]  # Zero resubmissions on restart!


def test_q07_three_minutes_silence_halts_without_reconnect_tick(tmp_path: Path) -> None:
    venue = _FakeVenue()
    alerts: list[str] = []
    # No ticks after 09:30:00; timer fires at 09:33:00 (180s silence!).
    events = [
        {"kind": "timer", "now_ts": _ts(9, 33, 0)},
        {"kind": "tick", "ts": _ts(9, 34, 10), "price": 25020.0, "now_ts": _ts(9, 34, 10)},
        {"kind": "tick", "ts": _ts(9, 35, 1), "price": 25022.0, "now_ts": _ts(9, 35, 1)},
        {"kind": "timer", "now_ts": _ts(15, 10, 0)},
    ]
    data_dir = tmp_path / "q07"
    rc = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=data_dir,
        rms_client=_client_for(venue),
        history_frame=_make_spot_history(15),
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 0),
        expected_expiry=date(2026, 3, 10),
        alert_fn=alerts.append,
    )
    assert venue.starts == []  # Halted on 3-minute silence before breakout tick!
    assert len(alerts) >= 1
    # Flat halted session still fails qualification!
    assert rc == 2


def test_q10_different_strikes_never_offset_in_budget() -> None:
    # Review focus #5: Buy 65 of 25000 CE and sell 65 of 25050 CE net to 0 across strikes -> MUST FAIL!
    orders = [
        {"order_id": "1", "symbol": "NIFTY10MAR2625000CE", "product": "MIS", "action": "BUY", "status": "COMPLETE", "quantity": 65, "filled_quantity": 65},
        {"order_id": "2", "symbol": "NIFTY10MAR2625050CE", "product": "MIS", "action": "SELL", "status": "COMPLETE", "quantity": 65, "filled_quantity": 65},
    ]
    for order in orders:
        order["average_price"] = 100
    assert _compute_realized_net_pnl_paise(orders, trade_date="2026-03-09") == (False, 0)


def test_q11_timeout_and_5xx_block_both_sides_and_alert(tmp_path: Path) -> None:
    for mode_err in ("timeout", "500"):
        venue = _FakeVenue()
        venue.fail_start_mode = mode_err
        alerts: list[str] = []
        events = [
            {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
            {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25020.0, "now_ts": _ts(9, 31, 1)},
            {"kind": "tick", "ts": _ts(9, 32, 10), "price": 24980.0, "now_ts": _ts(9, 32, 10)},  # PE attempt
            {"kind": "tick", "ts": _ts(9, 33, 1), "price": 24975.0, "now_ts": _ts(9, 33, 1)},
            {"kind": "timer", "now_ts": _ts(15, 10, 0)},
        ]
        data_dir = tmp_path / f"q11_{mode_err}"
        rc = run_strategy_session(
            CONFIG_PATH,
            "orb_nifty_1m",
            10,
            11,
            mode="sandbox",
            data_dir=data_dir,
            rms_client=_client_for(venue),
            history_frame=_make_spot_history(15),
            events=events,
            session_date="2026-03-09",
            start_now_ts=_ts(9, 30, 1),
            expected_expiry=date(2026, 3, 10),
            alert_fn=alerts.append,
        )
        assert rc == 2
        assert venue.starts == []
        assert len(alerts) >= 1
        with SessionStateStore(data_dir / "state.sqlite", lock_path=data_dir / "runner.lock") as st:
            summ = st.get_session_summary("2026-03-09")
            assert summ["halted"] is True
            assert st.can_dispatch_new_intent("2026-03-09") is False


def test_q09_shared_ce_pe_budget_and_two_start_cap(tmp_path: Path) -> None:
    venue = _FakeVenue()
    # Signal 1: CE breakout (09:30 close). Signal 2: PE breakout (09:32 close). Signal 3: CE breakout (09:34 close) -> capped at 2!
    events = [
        {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
        {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25000.0, "now_ts": _ts(9, 31, 1)},  # closes 09:30 -> CE #1
        {"kind": "tick", "ts": _ts(9, 32, 1), "price": 24985.0, "now_ts": _ts(9, 32, 1)},  # closes 09:31 inside
        {"kind": "tick", "ts": _ts(9, 33, 1), "price": 25000.0, "now_ts": _ts(9, 33, 1)},  # closes 09:32 -> PE #2
        {"kind": "tick", "ts": _ts(9, 34, 1), "price": 25018.0, "now_ts": _ts(9, 34, 1)},  # closes 09:33 inside
        {"kind": "tick", "ts": _ts(9, 35, 1), "price": 25018.0, "now_ts": _ts(9, 35, 1)},  # closes 09:34 -> CE #3 BLOCKED!
        {"kind": "timer", "now_ts": _ts(15, 10, 0)},
    ]
    data_dir = tmp_path / "q09"
    rc = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=data_dir,
        rms_client=_client_for(venue),
        history_frame=_make_spot_history(15),
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert venue.starts == [10, 11]  # Exactly 2 starts shared across CE and PE!
    assert rc == 0


def test_q06_q08_fill_outcomes_distinct_and_session_refuses_1500_cutoff(tmp_path: Path) -> None:
    from prism.live.rms_client import classify_order

    assert {
        classify_order({"status": "OPEN", "quantity": 65, "filled_quantity": 0}),
        classify_order({"status": "REJECTED", "quantity": 65, "filled_quantity": 0}),
        classify_order({"status": "OPEN", "quantity": 65, "filled_quantity": 30}),
        classify_order({"status": "CANCELLED", "quantity": 65, "filled_quantity": 65}),
    } == {"PENDING", "REJECTED", "PARTIAL", "FILLED"}

    # Breakout closing at 15:00 (14:59 bar) MUST NOT dispatch!
    venue = _FakeVenue()
    hist = _make_spot_history(344, close=25000.0)  # 09:15..14:58
    events = [
        {"kind": "tick", "ts": _ts(14, 59, 10), "price": 25020.0, "now_ts": _ts(14, 59, 10)},
        {"kind": "tick", "ts": _ts(15, 0, 1), "price": 25020.0, "now_ts": _ts(15, 0, 1)},  # closes 14:59 at 15:00 -> too late!
        {"kind": "timer", "now_ts": _ts(15, 10, 0)},
    ]
    rc = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "q06_cutoff",
        rms_client=_client_for(venue),
        history_frame=hist,
        events=events,
        session_date="2026-03-09",
        start_now_ts=_ts(14, 59, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert venue.starts == []
    assert rc == 0


def test_review_fixes_realized_loss_budget_stuck_1510_expiry_and_reconcile(tmp_path: Path) -> None:
    # Critical #1 & Q09: Trade #1 realizes -3,250 loss (BUY 100, SELL 50, qty 65) -> Trade #2 MUST be blocked!
    venue_loss = _FakeVenue()
    orig_handler = venue_loss.transport()

    def loss_transport(req: httpx.Request) -> httpx.Response:
        resp = orig_handler.handle_request(req)
        if req.url.path == "/api/v1/strategy/orders" and resp.status_code == 200:
            payload = json.loads(resp.content.decode("utf-8"))
            for o in payload["data"]["orders"]:
                if o.get("action") == "SELL":
                    o["average_price"] = 50.0  # (50 - 100) * 65 = -3250!
            return httpx.Response(200, json=payload)
        return resp

    events_two = [
        {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
        {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25000.0, "now_ts": _ts(9, 31, 1)},  # closes 09:30 -> CE #1 (-3250!)
        {"kind": "tick", "ts": _ts(9, 32, 1), "price": 24985.0, "now_ts": _ts(9, 32, 1)},  # closes 09:31 inside
        {"kind": "tick", "ts": _ts(9, 33, 1), "price": 25000.0, "now_ts": _ts(9, 33, 1)},  # closes 09:32 -> PE #2 BLOCKED!
    ]
    t_cur = int(_ts(9, 34, 1))
    while t_cur <= int(_ts(15, 5, 1)):
        events_two.append({"kind": "tick", "ts": float(t_cur), "price": 25000.0, "now_ts": float(t_cur)})
        t_cur += 60
    events_two.append({"kind": "timer", "now_ts": _ts(15, 10, 0)})

    loss_client = RmsClient(
        host="http://127.0.0.1:5000",
        api_key="CANARY_SECRET_KEY_999",
        timeout_seconds=1.0,
        transport=httpx.MockTransport(loss_transport),
    )
    rc_loss = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "rev_q09_loss",
        rms_client=loss_client,
        history_frame=_make_spot_history(15),
        events=events_two,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert venue_loss.starts == [10]  # Second trade blocked by realized loss budget!
    assert rc_loss == 0

    # Prism derives the expected expiry for its decision and leaves execution to RMS.
    venue_no_exp = _FakeVenue()
    venue_no_exp.start_strike = 25050
    events_one = [
        {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
        {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25018.0, "now_ts": _ts(9, 31, 1)},
        {"kind": "timer", "now_ts": _ts(15, 10, 0)},
    ]
    rc_no_exp = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "rev_no_exp",
        rms_client=_client_for(venue_no_exp),
        history_frame=_make_spot_history(15),
        events=events_one,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=None,
    )
    assert rc_no_exp == 0
    assert venue_no_exp.stops == []

    # Critical #4 & Q10: stuck exit at 15:10 fails closure (exit 2), alerts, writes incident files.
    venue_stuck = _FakeVenue()
    venue_stuck.auto_flat_at_1505 = False
    alerts_stuck: list[str] = []
    rc_stuck = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "rev_stuck",
        rms_client=_client_for(venue_stuck),
        history_frame=_make_spot_history(15),
        events=events_two,
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
        alert_fn=alerts_stuck.append,
    )
    assert rc_stuck == 2
    assert len(alerts_stuck) >= 1
    assert venue_stuck.stops == []
    sdirs = list((tmp_path / "rev_stuck" / "sessions").iterdir())
    assert (sdirs[0] / "qualification.json").is_file()
    assert json.loads((sdirs[0] / "qualification.json").read_text(encoding="utf-8"))["passed"] is False

    assert _compute_realized_net_pnl_paise(
        [{"filled_quantity": "bad"}], trade_date="2026-03-09"
    ) == (False, 0)

    # Important #7: pre-send freshness rechecked against clock_fn after status() HTTP calls!
    now_box = {"t": _ts(9, 31, 1)}
    venue_clk = _FakeVenue()
    orig_clk_t = venue_clk.transport()

    def slow_status_transport(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/strategy/status" and venue_clk.starts == []:
            now_box["t"] += 10.0  # Simulate slow HTTP pushing candle past 5s freshness window!
        return orig_clk_t.handle_request(req)

    rc_stale = run_strategy_session(
        CONFIG_PATH,
        "orb_nifty_1m",
        10,
        11,
        mode="sandbox",
        data_dir=tmp_path / "rev_stale_clk",
        rms_client=RmsClient(host="http://127.0.0.1:5000", api_key="KEY", timeout_seconds=1.0, transport=httpx.MockTransport(slow_status_transport)),
        history_frame=_make_spot_history(15),
        events=[
            {"kind": "tick", "ts": _ts(9, 30, 10), "price": 25015.0, "now_ts": _ts(9, 30, 10)},
            {"kind": "tick", "ts": _ts(9, 31, 1), "price": 25018.0, "now_ts": _ts(9, 31, 1)},
            {"kind": "timer", "now_ts": _ts(15, 10, 0)},
        ],
        session_date="2026-03-09",
        start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
        clock_fn=lambda: now_box["t"],
    )
    assert venue_clk.starts == []  # Freshness recheck caught slow status()!
    assert rc_stale == 0
    stale_sdir = next((tmp_path / "rev_stale_clk" / "sessions").iterdir())
    assert "stale_before_send" in (stale_sdir / "session_audit.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("exit_price, starts", [(110, [10, 11]), (50, [10])])
def test_delayed_ce_result_updates_pe_budget(tmp_path, exit_price, starts):
    venue = _FakeVenue()
    venue.auto_flat_at_1505 = False

    def tick(minute, second, price):
        ts = _ts(9, minute, second)
        return {"kind": "tick", "ts": ts, "now_ts": ts, "price": price}

    def stream():
        yield tick(30, 10, 25015)
        yield tick(31, 1, 25000)
        assert venue.starts == [10]
        rid = venue.status_map[10]["active_run_id"]
        venue.status_map[10].update(status="idle", active_run_id=None)
        symbol = venue.orders[(10, rid)][0]["symbol"]
        venue.orders[(10, rid)] = [
            dict(symbol=symbol, product="MIS", action=action, status="filled",
                 qty=65, filled_qty=65, avg_fill_price=price, charges=10)
            for action, price in [("BUY", 100), ("SELL", exit_price)]
        ]
        venue.auto_flat_at_1505 = True
        yield tick(32, 1, 24985)
        yield tick(33, 1, 25000)

    rc = run_strategy_session(
        CONFIG_PATH, "orb_nifty_1m", 10, 11, mode="sandbox", data_dir=tmp_path,
        rms_client=_client_for(venue), history_frame=_make_spot_history(15),
        events=stream(), session_date="2026-03-09", start_now_ts=_ts(9, 30, 1),
        expected_expiry=date(2026, 3, 10),
    )
    assert venue.starts == starts
    assert rc == 0
    audit = next(tmp_path.rglob("session_audit.jsonl")).read_text().splitlines()
    results = [json.loads(row) for row in audit if "realized_result" in row]
    assert results[0]["net_pnl_paise"] == (exit_price - 100) * 6500 - 2000


def test_sandbox_feed_buffers_during_history_and_disconnects(monkeypatch, tmp_path):
    from prism.live import oa
    from types import SimpleNamespace
    from prism.live import runner

    venue = _FakeVenue()
    clock = iter([_ts(9, 30, 1), _ts(9, 30, 10), _ts(9, 31, 1), _ts(9, 31, 1), _ts(15, 10, 1)])

    class Feed:
        closed = False

        def connect(self):
            return True

        def subscribe_ltp(self, instruments, on_data_received):
            self.receive = on_data_received
            return True

        def history(self, **kwargs):
            for ts, price in [(_ts(9, 30, 10), 25015), (_ts(9, 31, 1), 25000)]:
                self.receive({"symbol": "NIFTY", "exchange": "NSE_INDEX",
                              "data": {"timestamp": ts * 1000, "ltp": price}})
            return _make_spot_history(15)

        def disconnect(self):
            self.closed = True

    feed = Feed()
    monkeypatch.setenv("OPENALGO_API_KEY", "offline")
    monkeypatch.setattr(oa, "openalgo_api", lambda **kw: feed)
    monkeypatch.setattr(runner, "wall_time", lambda: next(clock))
    monkeypatch.setattr(runner, "RmsClient", lambda **kw: _client_for(venue))
    rc = runner.run_openalgo_feed(SimpleNamespace(
        config=str(CONFIG_PATH), strategy="orb_nifty_1m", ce_rms_id=10, pe_rms_id=11,
        mode="sandbox", expiry="2026-03-10", data_dir=str(tmp_path),
    ))
    assert venue.starts == [10]
    assert feed.closed
    assert rc == 0


def test_preopen_silence_does_not_halt_session(tmp_path):
    venue = _FakeVenue()
    rc = run_strategy_session(
        CONFIG_PATH, "orb_nifty_1m", 10, 11, data_dir=tmp_path,
        rms_client=_client_for(venue), history_frame=_make_spot_history(15, day="2026-03-06"),
        events=[{"kind": "timer", "now_ts": _ts(9, 15, 1)}],
        session_date="2026-03-09", start_now_ts=_ts(9, 10, 0),
        expected_expiry=date(2026, 3, 10),
    )
    assert rc == 0
    assert venue.starts == []
