"""Offline Phase 4 TDD suite for the sandbox-only Direct OpenAlgo adapter.

Exercises real OpenAlgoGateway HTTP serialization over httpx.MockTransport,
real SQLite WAL DirectLedger, and real DirectDispatcher with FileLock.
No network calls, credentials, or broker orders.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import httpx
import pytest

from prism.credentials import OpenAlgoCreds
from prism.live.direct_ledger import DirectLedger, DuplicateIntentError
from prism.live.direct_runner import (
    DirectDispatcher,
    OrderRequest,
    RateLimitError,
    ValidationError,
)
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError

IST = timezone(timedelta(hours=5, minutes=30))
AT = datetime(2026, 3, 9, 9, 31, tzinfo=IST)
EXPIRY = date(2026, 3, 10)
SYM_25000 = "NIFTY10MAR2625000CE"
SYM_25050 = "NIFTY10MAR2625050CE"


class FakeClock:
    def __init__(self, start_ns: int = 1_000_000_000_000) -> None:
        self.now = start_ns

    def __call__(self) -> int:
        return self.now

    def advance_ms(self, ms: int) -> None:
        self.now += ms * 1_000_000


def _isolated() -> IsolationReport:
    return IsolationReport(
        isolated=True,
        checks={"all": True},
        failures=[],
        version="2.0.4.3",
        head_commit="abc1234",
        config_fingerprint="0123456789abcdef",
        env_tracked_by_git=False,
    )


def _creds() -> OpenAlgoCreds:
    return OpenAlgoCreds(
        api_key="test-fake-key-redacted",
        host="http://127.0.0.1:5000",
        ws_url="ws://127.0.0.1:8765",
        webhook_token=None,
    )


@dataclass
class FakeOpenAlgoServer:
    """In-memory OpenAlgo 2.0.4.3 sandbox REST server with broker position netting."""

    analyze_mode: bool = True
    mode: str = "analyze"
    auto_fill: bool = True
    fill_price: float = 110.05
    partial_first_fill: int | None = None
    lose_next_place_ack: bool = False
    lose_next_cancel_ack: bool = False
    refuse_next_place: str | None = None
    next_order_num: int = 100
    next_trade_num: int = 500
    orders: dict[str, dict] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    http_log: list[tuple[str, dict]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    start_barrier: threading.Barrier | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _net_positions(self) -> list[dict]:
        by_key: dict[tuple[str, str, str], dict] = {}
        for tr in self.trades:
            key = (tr["symbol"], tr["exchange"], tr["product"])
            row = by_key.setdefault(
                key,
                {
                    "symbol": tr["symbol"],
                    "exchange": tr["exchange"],
                    "product": tr["product"],
                    "quantity": 0,
                    "average_price": 0.0,
                    "ltp": self.fill_price,
                    "pnl": 0.0,
                },
            )
            signed = int(tr["quantity"]) if tr["action"] == "BUY" else -int(tr["quantity"])
            row["quantity"] += signed
            row["average_price"] = tr["average_price"]
        return [
            {
                **r,
                "quantity": str(r["quantity"]),
                "average_price": f"{r['average_price']:.2f}",
                "ltp": f"{r['ltp']:.2f}",
                "pnl": f"{r['pnl']:.2f}",
            }
            for r in by_key.values()
        ]

    def inject_fill(self, order_id: str, qty: int, price: float | None = None, *, trade_id: str | None = None) -> str:
        with self._lock:
            order = self.orders[order_id]
            px = self.fill_price if price is None else float(price)
            tid = trade_id or f"T{self.next_trade_num}"
            self.next_trade_num += 1
            order["filled_quantity"] += int(qty)
            order["pending_quantity"] = max(0, int(order["quantity"]) - order["filled_quantity"])
            order["average_price"] = px
            if order["pending_quantity"] == 0:
                order["order_status"] = "complete"
            else:
                order["order_status"] = "partially filled"
            self.trades.append(
                {
                    "tradeid": tid,
                    "orderid": order_id,
                    "strategy": order["strategy"],
                    "symbol": order["symbol"],
                    "exchange": order["exchange"],
                    "product": order["product"],
                    "action": order["action"],
                    "quantity": int(qty),
                    "average_price": round(px, 2),
                    "price": round(px, 2),
                    "trade_value": round(px * int(qty), 2),
                    "timestamp": "09:31:00",
                }
            )
            return tid

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8"))
        with self._lock:
            self.http_log.append((path, {k: v for k, v in body.items() if k != "apikey"}))

        if path == "/api/v1/analyzer":
            return httpx.Response(
                200,
                json={"status": "success", "data": {"analyze_mode": self.analyze_mode, "mode": self.mode}},
            )
        if path == "/api/v1/orderbook":
            with self._lock:
                return httpx.Response(
                    200,
                    json={"status": "success", "data": {"orders": list(self.orders.values()), "statistics": {}}},
                )
        if path == "/api/v1/tradebook":
            with self._lock:
                return httpx.Response(200, json={"status": "success", "data": list(self.trades)})
        if path == "/api/v1/positionbook":
            with self._lock:
                return httpx.Response(200, json={"status": "success", "data": self._net_positions()})
        if path == "/api/v1/funds":
            return httpx.Response(200, json={"status": "success", "data": {"availablecash": "50000.00"}})
        if path == "/api/v1/orderstatus":
            oid = str(body["orderid"])
            with self._lock:
                order = self.orders.get(oid)
            if order is None:
                return httpx.Response(404, json={"status": "error", "message": "not found"})
            return httpx.Response(200, json={"status": "success", "data": dict(order)})

        if path == "/api/v1/placeorder":
            if self.start_barrier is not None:
                self.start_barrier.wait(timeout=5)
            with self._lock:
                if self.refuse_next_place is not None:
                    msg = self.refuse_next_place
                    self.refuse_next_place = None
                    return httpx.Response(400, json={"status": "error", "message": msg})
                self.next_order_num += 1
                oid = str(self.next_order_num)
                qty = int(float(body["quantity"]))
                pricetype = body["pricetype"]
                status = "trigger pending" if pricetype in ("SL", "SL-M") else "open"
                order = {
                    "orderid": oid,
                    "strategy": body["strategy"],
                    "symbol": body["symbol"],
                    "exchange": body["exchange"],
                    "action": body["action"].upper(),
                    "product": body["product"],
                    "pricetype": pricetype,
                    "price": float(body["price"]),
                    "trigger_price": float(body["trigger_price"]),
                    "quantity": qty,
                    "filled_quantity": 0,
                    "pending_quantity": qty,
                    "average_price": 0.0,
                    "order_status": status,
                    "rejection_reason": "",
                    "timestamp": "09-Mar-2026 09:31:00",
                }
                self.orders[oid] = order
                lose = self.lose_next_place_ack
                self.lose_next_place_ack = False
                auto = self.auto_fill and pricetype not in ("SL", "SL-M")
                first_fill = self.partial_first_fill
                self.partial_first_fill = None
            if auto:
                fill_qty = first_fill if first_fill is not None else qty
                px = float(body["price"]) if float(body["price"]) > 0 else self.fill_price
                self.inject_fill(oid, fill_qty, price=px)
            if lose:
                raise httpx.ReadTimeout("simulated lost placeorder ack")
            return httpx.Response(200, json={"status": "success", "orderid": oid, "mode": "analyze"})

        if path == "/api/v1/modifyorder":
            oid = str(body["orderid"])
            with self._lock:
                order = self.orders[oid]
                order["quantity"] = int(float(body["quantity"]))
                order["pending_quantity"] = max(0, order["quantity"] - order["filled_quantity"])
                order["price"] = float(body["price"])
                order["trigger_price"] = float(body["trigger_price"])
            return httpx.Response(200, json={"status": "success", "orderid": oid})

        if path == "/api/v1/cancelorder":
            oid = str(body["orderid"])
            with self._lock:
                lose = self.lose_next_cancel_ack
                self.lose_next_cancel_ack = False
                if lose:
                    raise httpx.ReadTimeout("simulated lost cancel ack")
                order = self.orders[oid]
                if order["order_status"] not in ("complete", "rejected"):
                    order["order_status"] = "cancelled"
                    order["pending_quantity"] = 0
            return httpx.Response(200, json={"status": "success", "orderid": oid})

        if path in ("/api/v1/closeposition", "/api/v1/cancelallorder"):
            raise AssertionError(f"DirectDispatcher must NEVER call {path}")
        return httpx.Response(404, json={"status": "error", "message": f"unexpected path {path}"})

    def count_calls(self, path: str) -> int:
        return sum(1 for p, _ in self.http_log if p == path)

    def net_qty(self, symbol: str) -> int:
        for row in self._net_positions():
            if row["symbol"] == symbol:
                return int(row["quantity"])
        return 0


def _make_dispatcher(
    tmp_path: Path,
    server: FakeOpenAlgoServer,
    *,
    capital: Decimal = Decimal("50000"),
    max_daily_loss: Decimal = Decimal("10000"),
    max_orders_per_second: int = 8,
    clock: FakeClock | None = None,
    isolation: IsolationReport | None = None,
) -> DirectDispatcher:
    gw = OpenAlgoGateway(
        _creds(),
        isolation or _isolated(),
        expected_mode="sandbox",
        transport=server.transport(),
    )
    ledger = DirectLedger(tmp_path / "direct.sqlite")
    return DirectDispatcher(
        gw,
        ledger,
        lock_path=tmp_path / "direct.lock",
        account="dhan_sandbox_1",
        capital=capital,
        max_daily_loss=max_daily_loss,
        max_orders_per_second=max_orders_per_second,
        clock_ns=clock or FakeClock(),
    )


def _req(
    owner: str = "Orb",
    *,
    symbol: str = SYM_25000,
    expiry: date = EXPIRY,
    strike: Decimal = Decimal("25000"),
    opt_type: str = "CE",
    qty: int = 65,
    lot_size: int = 65,
    price: Decimal | None = Decimal("110.05"),
    pricetype: str = "LIMIT",
    product: str = "MIS",
    trigger_price: Decimal | None = None,
    bar_ts: int | None = None,
    tick_size: Decimal = Decimal("0.05"),
) -> OrderRequest:
    return OrderRequest(
        owner=owner,
        session_date=AT.date().isoformat(),
        bar_ts=int(AT.timestamp()) if bar_ts is None else int(bar_ts),
        underlying="NIFTY",
        expiry=expiry,
        strike=strike,
        opt_type=opt_type,  # type: ignore[arg-type]
        symbol=symbol,
        exchange="NFO",
        product=product,
        pricetype=pricetype,
        qty=qty,
        lot_size=lot_size,
        tick_size=tick_size,
        price=price,
        trigger_price=trigger_price,
    )


def test_order_validation_decimal_ticks_exact_contract_and_safety(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server)

    # Valid Decimal tick (110.05) passes and sends exact payload to /api/v1/placeorder.
    res = disp.enter(_req(price=Decimal("110.05")))
    assert res["status"] == "sent"
    place_calls = [b for p, b in server.http_log if p == "/api/v1/placeorder"]
    assert len(place_calls) == 1
    assert place_calls[0]["price"] == 110.05
    assert place_calls[0]["pricetype"] == "LIMIT"
    assert place_calls[0]["product"] == "MIS"
    assert place_calls[0]["symbol"] == SYM_25000

    # Bad tick (110.03), CNC on F&O, MARKET default refusal, bad lot, mismatched symbol/expiry/strike.
    bad_cases = [
        _req("BadTick", price=Decimal("110.03")),
        _req("BadZero", price=Decimal("0")),
        _req("BadCnc", product="CNC"),
        _req("BadMkt", pricetype="MARKET", price=None),
        _req("BadLot", qty=64),
        _req("BadSym", symbol=SYM_25050, strike=Decimal("25000")),
        _req("BadExp", expiry=date(2026, 3, 17)),
        _req("BadSide", opt_type="PE"),
        _req("BadSlNoTrig", pricetype="SL", price=Decimal("90.00"), trigger_price=None),
    ]
    for bad in bad_cases:
        with pytest.raises(ValidationError):
            disp.enter(bad)
    assert server.count_calls("/api/v1/placeorder") == 1


@pytest.mark.parametrize("mode_flag", ["analyzer_off", "isolated_off"])
def test_sandbox_mode_guard_blocks_before_any_placeorder(tmp_path: Path, mode_flag: str) -> None:
    server = FakeOpenAlgoServer(analyze_mode=(mode_flag != "analyzer_off"))
    iso = (
        _isolated()
        if mode_flag != "isolated_off"
        else IsolationReport(False, {"x": False}, ["not isolated"], "2.0.4.3", None, None, False)
    )
    disp = _make_dispatcher(tmp_path, server, isolation=iso)
    with pytest.raises(SandboxBlockedError):
        disp.enter(_req())
    assert server.count_calls("/api/v1/placeorder") == 0


def test_shared_monotonic_rate_limiter_across_instances(tmp_path: Path) -> None:
    clock = FakeClock()
    server = FakeOpenAlgoServer()
    d1 = _make_dispatcher(tmp_path, server, max_orders_per_second=3, clock=clock, capital=Decimal("500000"))
    d2 = _make_dispatcher(tmp_path, server, max_orders_per_second=3, clock=clock, capital=Decimal("500000"))

    base_ts = int(AT.timestamp())
    assert d1.enter(_req("S1", bar_ts=base_ts))["status"] == "sent"
    clock.advance_ms(100)
    assert d2.enter(_req("S2", bar_ts=base_ts))["status"] == "sent"
    clock.advance_ms(100)
    assert d1.enter(_req("S3", bar_ts=base_ts))["status"] == "sent"
    clock.advance_ms(100)
    with pytest.raises(RateLimitError):
        d2.enter(_req("S4", bar_ts=base_ts))
    assert server.count_calls("/api/v1/placeorder") == 3

    # Advance past the 1s rolling window from the first call.
    clock.advance_ms(800)
    assert d2.enter(_req("S4", bar_ts=base_ts + 60))["status"] == "sent"
    assert server.count_calls("/api/v1/placeorder") == 4


def test_a1_shared_contract_netted_position_and_shared_capital(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server, capital=Decimal("50000"))

    assert disp.enter(_req("Orb", price=Decimal("110.00")))["status"] == "sent"
    assert disp.enter(_req("Ema", price=Decimal("110.00")))["status"] == "sent"
    disp.reconcile()
    assert server.net_qty(SYM_25000) == 130
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 65
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Ema", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 65

    # Place separate protective stops per owner for their own filled qty only.
    s_orb = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 1)
    s_ema = disp.sync_stop("Ema", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 1)
    assert s_orb["status"] == "stop_placed" and s_orb["qty"] == 65
    assert s_ema["status"] == "stop_placed" and s_ema["qty"] == 65

    # Exit ONLY Orb — must cancel Orb's stop, never touch Ema's stop or call closeposition.
    ex = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("109.95"), bar_ts=int(AT.timestamp()) + 60)
    assert ex["status"] == "exit_sent" and ex["qty"] == 65
    disp.reconcile()
    assert server.net_qty(SYM_25000) == 65
    assert server.orders[s_orb["order_id"]]["order_status"] == "cancelled"
    assert server.orders[s_ema["order_id"]]["order_status"] == "trigger pending"
    assert server.count_calls("/api/v1/closeposition") == 0

    # Shared capital: ₹10,000 allows one ₹7,150 buy, blocks the second.
    s2 = FakeOpenAlgoServer()
    d_tight = _make_dispatcher(tmp_path / "tight", s2, capital=Decimal("10000"))
    assert d_tight.enter(_req("Orb", price=Decimal("110.00")))["status"] == "sent"
    d_tight.reconcile()
    blocked = d_tight.enter(_req("Ema", price=Decimal("110.00")))
    assert blocked["status"] == "rejected_local"
    assert blocked["reason"] == "insufficient_capital"
    assert s2.count_calls("/api/v1/placeorder") == 1


def test_a2_exact_contract_preserved_when_spot_moves(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server)
    # Decision was fixed at 25000 CE even if underlying moved later.
    res = disp.enter(_req("Orb", symbol=SYM_25000, strike=Decimal("25000"), expiry=EXPIRY, qty=65))
    assert res["status"] == "sent"
    placed = [b for p, b in server.http_log if p == "/api/v1/placeorder"][0]
    assert placed["symbol"] == SYM_25000
    assert int(placed["quantity"]) == 65


def test_a3_partial_fill_stop_sync_and_late_fill_during_cancel(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(partial_first_fill=65)
    disp = _make_dispatcher(tmp_path, server)

    entry = disp.enter(_req("Orb", qty=130, price=Decimal("110.00")))
    entry_oid = entry["order_id"]
    disp.reconcile()

    # Protect strictly the 65 filled units, NOT 130 intended units.
    st1 = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    assert st1["status"] == "stop_placed" and st1["qty"] == 65
    stop_oid = st1["order_id"]

    # Exit requested while entry still has 65 working and stop covers 65:
    # must request cancel of working entry & stop and stay STOP_PENDING (no SELL yet!).
    step1 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 60)
    assert step1["status"] == "cancel_pending"
    assert server.count_calls("/api/v1/placeorder") == 2  # entry + stop only

    # Inject a late fill of the remaining 65 during cancellation (and duplicate tradebook read on reconcile).
    server.inject_fill(entry_oid, 65, price=110.00, trade_id="LATE_FILL_1")
    disp.reconcile()
    disp.reconcile()  # Idempotent: trade_id must NOT double-count!
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 130
    # Protective stop stayed active while entry cancellation was still pending (no naked gap).
    assert server.orders[stop_oid]["order_status"] == "trigger pending"

    # Now exit_owner cancels the stop (confirmed via orderstatus) and sells exact 130 (no duplicate sell, no reversal).
    step2 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 61)
    assert step2["status"] == "exit_sent" and step2["qty"] == 130
    assert server.orders[stop_oid]["order_status"] == "cancelled"
    disp.reconcile()
    assert server.net_qty(SYM_25000) == 0
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 0


def test_a3_partial_fill_modifies_existing_stop_qty(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(partial_first_fill=65)
    disp = _make_dispatcher(tmp_path, server)
    entry = disp.enter(_req("Orb", qty=130, price=Decimal("110.00")))
    disp.reconcile()
    st1 = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    assert st1["qty"] == 65
    server.inject_fill(entry["order_id"], 65, price=110.00)
    disp.reconcile()
    st2 = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 20)
    assert st2["status"] == "stop_modified" and st2["qty"] == 130
    assert server.orders[st1["order_id"]]["quantity"] == 130


def test_a4_schema_rejects_null_identity_columns(tmp_path: Path) -> None:
    ledger = DirectLedger(tmp_path / "direct.sqlite")
    with pytest.raises((sqlite3.IntegrityError, ValueError)):
        with ledger._connect() as db:
            db.execute(
                """
                INSERT INTO intents (
                    intent_id, env, account, owner, session_date, bar_ts, action, leg_id, ordinal,
                    symbol, exchange, product, order_action, pricetype, qty, limit_price, trigger_price,
                    expiry, strike, opt_type, status, created_ns, updated_ns
                ) VALUES ('id1', 'sandbox', 'acct', 'Orb', '2026-03-09', 100, 'ENTRY', NULL, 0,
                          'NIFTY10MAR2625000CE', 'NFO', 'MIS', 'BUY', 'LIMIT', 65, '110.00', '0',
                          '2026-03-10', '25000', 'CE', 'RESERVED', 1, 1)
                """
            )
    with pytest.raises(DuplicateIntentError):
        ledger.reserve_intent(
            env="sandbox", account="acct", owner="Orb", session_date="2026-03-09", bar_ts=100,
            action="ENTRY", leg_id="entry", ordinal=0, symbol=SYM_25000, exchange="NFO",
            product="MIS", order_action="BUY", pricetype="LIMIT", qty=65,
            limit_price=Decimal("110.00"), trigger_price=Decimal("0"),
            expiry="2026-03-10", strike=Decimal("25000"), opt_type="CE",
            reserved_amount=Decimal("7150.00"), now_ns=1,
        )
        ledger.reserve_intent(
            env="sandbox", account="acct", owner="Orb", session_date="2026-03-09", bar_ts=100,
            action="ENTRY", leg_id="entry", ordinal=0, symbol=SYM_25000, exchange="NFO",
            product="MIS", order_action="BUY", pricetype="LIMIT", qty=65,
            limit_price=Decimal("110.00"), trigger_price=Decimal("0"),
            expiry="2026-03-10", strike=Decimal("25000"), opt_type="CE",
            reserved_amount=Decimal("7150.00"), now_ns=2,
        )


def test_a4_concurrent_threads_and_two_processes_send_once(tmp_path: Path) -> None:
    # Two threads sharing one DB + FileLock.
    server = FakeOpenAlgoServer()
    d1 = _make_dispatcher(tmp_path, server)
    d2 = _make_dispatcher(tmp_path, server)
    barrier = threading.Barrier(2)

    def worker(disp: DirectDispatcher) -> str:
        barrier.wait(timeout=5)
        return disp.enter(_req("Orb"))["status"]

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(worker, [d1, d2]))
    assert sorted(results) == ["duplicate_ignored", "sent"]
    assert server.count_calls("/api/v1/placeorder") == 1

    # Two OS subprocesses sharing the same SQLite DB and FileLock!
    db_file = tmp_path / "proc.sqlite"
    lock_file = tmp_path / "proc.lock"
    send_log = tmp_path / "sends.jsonl"
    child_code = """
import json, pathlib, sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import httpx
from prism.credentials import OpenAlgoCreds
from prism.live.direct_ledger import DirectLedger
from prism.live.direct_runner import DirectDispatcher, OrderRequest
from prism.live.isolation import IsolationReport
from prism.live.oa import OpenAlgoGateway

db_path, lock_path, log_path, tag = sys.argv[1:5]
def handle(req):
    if req.url.path == '/api/v1/analyzer':
        return httpx.Response(200, json={'status': 'success', 'data': {'analyze_mode': True, 'mode': 'analyze'}})
    if req.url.path == '/api/v1/placeorder':
        with open(log_path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'tag': tag}) + '\\n')
        return httpx.Response(200, json={'status': 'success', 'orderid': f'OID-{tag}', 'mode': 'analyze'})
    return httpx.Response(404, json={'status': 'error'})

gw = OpenAlgoGateway(
    OpenAlgoCreds(host='http://127.0.0.1:5000', ws_url='ws://127.0.0.1:8765', api_key='fake', webhook_token=None),
    IsolationReport(True, {'all': True}, [], '2.0.4.3', None, None, False),
    expected_mode='sandbox',
    transport=httpx.MockTransport(handle),
)
disp = DirectDispatcher(
    gw, DirectLedger(pathlib.Path(db_path)),
    lock_path=pathlib.Path(lock_path),
    account='dhan_sandbox_1',
    capital=Decimal('50000'),
    max_daily_loss=Decimal('10000'),
)
req = OrderRequest(
    owner='Orb', session_date='2026-03-09', bar_ts=1773028860,
    underlying='NIFTY', expiry=date(2026, 3, 10), strike=Decimal('25000'),
    opt_type='CE', symbol='NIFTY10MAR2625000CE', exchange='NFO',
    product='MIS', pricetype='LIMIT', qty=65, lot_size=65,
    tick_size=Decimal('0.05'), price=Decimal('110.05'), trigger_price=None,
)
print(json.dumps(disp.enter(req)))
"""
    child_env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    p1 = subprocess.Popen(
        [sys.executable, "-c", child_code, str(db_file), str(lock_file), str(send_log), "p1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=child_env,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", child_code, str(db_file), str(lock_file), str(send_log), "p2"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=child_env,
    )
    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    statuses = sorted([json.loads(out1)["status"], json.loads(out2)["status"]])
    assert statuses == ["duplicate_ignored", "sent"]
    assert len(send_log.read_text(encoding="utf-8").splitlines()) == 1
    with sqlite3.connect(db_file) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_a4_lost_ack_restart_blocks_retry_then_reconciles(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(lose_next_place_ack=True)
    disp = _make_dispatcher(tmp_path, server)
    res = disp.enter(_req("Orb"))
    assert res["status"] == "unknown"
    assert server.count_calls("/api/v1/placeorder") == 1

    # Simulate process restart with a fresh DirectDispatcher over the same SQLite DB.
    restarted = _make_dispatcher(tmp_path, server)
    assert restarted.enter(_req("Orb", bar_ts=int(AT.timestamp()) + 60))["status"] == "blocked_unresolved"
    assert server.count_calls("/api/v1/placeorder") == 1

    # Reconcile finds the unique matching broker order & fill and unblocks attribution.
    report = restarted.reconcile()
    assert report["ok"] is True
    assert restarted.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 65


def test_a4_ambiguous_unknown_intent_halts_reconcile(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(lose_next_place_ack=True)
    disp = _make_dispatcher(tmp_path, server)
    assert disp.enter(_req("Orb"))["status"] == "unknown"
    # Inject a second identical order on the broker side so matching is ambiguous.
    server.orders["999"] = dict(next(iter(server.orders.values())), orderid="999")
    report = disp.reconcile()
    assert report["ok"] is False
    assert "RECONCILE_MISMATCH" in report["halted_owners"]["Orb"]
    assert disp.enter(_req("Orb", bar_ts=int(AT.timestamp()) + 60))["status"] == "halted"


def test_a5_daily_loss_kill_switch_and_deadline_freeze(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server, capital=Decimal("50000"), max_daily_loss=Decimal("500"))
    disp.enter(_req("Orb", price=Decimal("110.00")))
    disp.reconcile()

    # Mark price drops ₹10 -> unrealized = -650 <= -500 limit -> LOSS_LIMIT halt persisted across restart!
    risk = disp.check_daily_loss(AT.date().isoformat(), marks={SYM_25000: Decimal("100.00")})
    assert risk["halted"] is True and risk["reason"] == "LOSS_LIMIT"
    restarted = _make_dispatcher(tmp_path, server, capital=Decimal("50000"), max_daily_loss=Decimal("500"))
    assert restarted.enter(_req("Ema", bar_ts=int(AT.timestamp()) + 60))["status"] == "halted"

    # Kill switch blocks further entries and cancels/exits owned exposure safely.
    ks = restarted.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("100.00")}, bar_ts=int(AT.timestamp()) + 120)
    assert ks["halted_reason"] == "KILL_SWITCH"
    restarted.reconcile()
    assert server.net_qty(SYM_25000) == 0

    # Missed square-off deadline with pending cancel reports FREEZE (never flat).
    s2 = FakeOpenAlgoServer(lose_next_cancel_ack=True)
    d2 = _make_dispatcher(tmp_path / "dl", s2)
    d2.enter(_req("Orb", price=Decimal("110.00")))
    d2.reconcile()
    d2.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    dl = d2.enforce_deadline(
        AT.date().isoformat(),
        now_ist=AT.replace(hour=15, minute=10),
        prices={SYM_25000: Decimal("109.00")},
    )
    assert dl["status"] == "FREEZE"
    assert dl["unresolved_owners"] == ["Orb"]


def test_a5_broker_netting_mismatch_halts_owner(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer()
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", price=Decimal("110.00")))
    # Unexpected external manual trade on the same option contract breaks netting reconciliation.
    server.trades.append(
        {
            "tradeid": "EXT_1",
            "orderid": "EXTERNAL_999",
            "strategy": "manual",
            "symbol": SYM_25000,
            "exchange": "NFO",
            "product": "MIS",
            "action": "SELL",
            "quantity": 65,
            "average_price": 112.0,
            "price": 112.0,
            "trade_value": 7280.0,
            "timestamp": "09:32:00",
        }
    )
    report = disp.reconcile()
    assert report["ok"] is False
    assert "RECONCILE_MISMATCH" in report["halted_owners"]["Orb"]


def test_p1_kill_switch_cancels_unfilled_pending_entry_idempotently(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=False)
    disp = _make_dispatcher(tmp_path, server)

    entry = disp.enter(_req("Orb", price=Decimal("110.00")))
    assert entry["status"] == "sent"
    entry_oid = entry["order_id"]
    assert server.orders[entry_oid]["order_status"] == "open"

    # Kill switch works even with prices={} because cancelling a pending BUY needs no exit price.
    ks1 = disp.trigger_kill_switch(AT.date().isoformat(), prices={}, bar_ts=int(AT.timestamp()) + 10)
    assert ks1["halted_reason"] == "KILL_SWITCH"
    assert server.orders[entry_oid]["order_status"] == "cancelled"
    assert server.count_calls("/api/v1/cancelorder") == 1

    # Repeated kill switch call must be idempotent (no duplicate cancel or new order).
    ks2 = disp.trigger_kill_switch(AT.date().isoformat(), prices={}, bar_ts=int(AT.timestamp()) + 20)
    assert ks2["halted_reason"] == "KILL_SWITCH"
    assert server.count_calls("/api/v1/cancelorder") == 1
    assert server.count_calls("/api/v1/placeorder") == 1

    # Reconcile confirms terminal cancellation and releases cash reservation.
    rec = disp.reconcile()
    assert rec["ok"] is True
    assert disp.ledger.unresolved_owners("sandbox", "dhan_sandbox_1", AT.date().isoformat()) == []


def test_p1_repeated_kill_switch_and_exit_never_oversell_open_position(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)

    entry = disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    assert entry["status"] == "sent"
    disp.reconcile()
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 65

    # Disable auto fills so the SELL 65 exit stays open on the broker book.
    server.auto_fill = False
    ks1 = disp.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("109.00")}, bar_ts=int(AT.timestamp()) + 60)
    assert ks1["exits"][0]["status"] == "exit_sent"
    assert ks1["exits"][0]["qty"] == 65

    # Second kill switch and direct exit_owner must NOT place another SELL!
    ks2 = disp.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("109.00")}, bar_ts=int(AT.timestamp()) + 61)
    assert ks2["exits"][0]["status"] == "exit_already_working"
    ex2 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.50"), bar_ts=int(AT.timestamp()) + 62)
    assert ex2["status"] == "exit_already_working"
    assert ex2["pending_exit_qty"] == 65

    # Also repeat across a fresh restarted dispatcher over the same SQLite DB.
    restarted = _make_dispatcher(tmp_path, server)
    ks3 = restarted.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("108.00")}, bar_ts=int(AT.timestamp()) + 63)
    assert ks3["exits"][0]["status"] == "exit_already_working"

    sell_orders = [o for o in server.orders.values() if o["action"] == "SELL"]
    assert len(sell_orders) == 1
    assert sum(int(o["quantity"]) for o in sell_orders) == 65

    # Deadline enforcement reports FREEZE while SELL remains unfilled.
    dl = restarted.enforce_deadline(
        AT.date().isoformat(),
        now_ist=AT.replace(hour=15, minute=10),
        prices={SYM_25000: Decimal("108.00")},
    )
    assert dl["status"] == "FREEZE"
    assert dl["unresolved_owners"] == ["Orb"]
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1


def test_p0_pending_sell_accounting_blocks_duplicate_on_partial_exit(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=130, price=Decimal("110.00")))
    disp.reconcile()

    # Exit fills only 65 of 130, leaving 65 SELL working.
    server.partial_first_fill = 65
    ex1 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("109.00"), bar_ts=int(AT.timestamp()) + 60)
    assert ex1["status"] == "exit_sent" and ex1["qty"] == 130
    disp.reconcile()
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 65

    # Must NOT place a second SELL while 65 of the first exit is still working!
    ex2 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.50"), bar_ts=int(AT.timestamp()) + 61)
    assert ex2["status"] == "exit_already_working"
    assert ex2["pending_exit_qty"] == 65
    assert ex2["uncovered_qty"] == 0
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1

    # sync_stop must also refuse placing a STOP while a working EXIT covers the position.
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 62)
    assert st["status"] == "exit_already_working"
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1


def test_p0_ambiguous_exit_reconciles_before_resubmission(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()

    # Exit is accepted as open (unfilled) by broker, but ACK is lost.
    server.auto_fill = False
    server.lose_next_place_ack = True
    ex1 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("109.00"), bar_ts=int(AT.timestamp()) + 60)
    assert ex1["status"] == "unknown"

    # Restart before reconcile: neither exit_owner nor kill switch may place a second SELL.
    restarted = _make_dispatcher(tmp_path, server)
    ex2 = restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.50"), bar_ts=int(AT.timestamp()) + 61)
    assert ex2["status"] == "exit_pending_reconcile"
    ks = restarted.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("108.50")}, bar_ts=int(AT.timestamp()) + 62)
    assert ks["exits"][0]["status"] == "exit_pending_reconcile"
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1

    # Reconcile binds the broker's open SELL order; still must not place a duplicate SELL.
    rec = restarted.reconcile()
    assert rec["ok"] is True
    ex3 = restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 63)
    assert ex3["status"] == "exit_already_working"
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1


def test_p1_restart_during_pending_stop_cancel_then_single_exit(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    stop_oid = st["order_id"]

    # Cancel ACK is lost -> STOP_PENDING persisted in SQLite.
    server.lose_next_cancel_ack = True
    ex1 = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("109.00"), bar_ts=int(AT.timestamp()) + 60)
    assert ex1["status"] == "cancel_pending"

    # Restart: must NOT place a SELL or re-burn cancel while STOP_PENDING is unresolved.
    restarted = _make_dispatcher(tmp_path, server)
    ex2 = restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.50"), bar_ts=int(AT.timestamp()) + 61)
    assert ex2["status"] == "cancel_pending"
    assert server.count_calls("/api/v1/cancelorder") == 1
    assert len([o for o in server.orders.values() if o["pricetype"] == "LIMIT" and o["action"] == "SELL"]) == 0

    # Reconcile reflects actual broker status (still trigger pending) so next exit cancels it cleanly.
    server.auto_fill = False
    rec = restarted.reconcile()
    assert rec["ok"] is True
    assert server.orders[stop_oid]["order_status"] == "trigger pending"

    ex3 = restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.50"), bar_ts=int(AT.timestamp()) + 62)
    assert ex3["status"] == "exit_sent" and ex3["qty"] == 65
    assert server.orders[stop_oid]["order_status"] == "cancelled"
    assert len([o for o in server.orders.values() if o["pricetype"] == "LIMIT" and o["action"] == "SELL"]) == 1


def test_p0_kill_switch_reports_unknown_unfilled_entry_then_cancels_after_reconcile(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=False, lose_next_place_ack=True)
    disp = _make_dispatcher(tmp_path, server)
    res = disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    assert res["status"] == "unknown"
    entry_oid = next(iter(server.orders))

    ks1 = disp.trigger_kill_switch(AT.date().isoformat(), prices={}, bar_ts=int(AT.timestamp()) + 10)
    assert ks1["unresolved_unknown"] == ["Orb"]
    dl = disp.enforce_deadline(AT.date().isoformat(), now_ist=AT.replace(hour=15, minute=10), prices={})
    assert dl["status"] == "FREEZE"
    assert dl["unresolved_owners"] == ["Orb"]

    rec = disp.reconcile()
    assert rec["ok"] is True
    ks2 = disp.trigger_kill_switch(AT.date().isoformat(), prices={}, bar_ts=int(AT.timestamp()) + 20)
    assert ks2["unresolved_unknown"] == []
    assert server.orders[entry_oid]["order_status"] == "cancelled"
    disp.reconcile()
    assert disp.ledger.unresolved_owners("sandbox", "dhan_sandbox_1", AT.date().isoformat()) == []


def test_p0_ledger_blocks_duplicate_unresolved_exit_intent(tmp_path: Path) -> None:
    from prism.live.direct_ledger import UnresolvedStateError

    ledger = DirectLedger(tmp_path / "direct.sqlite")
    ledger.reserve_intent(
        env="sandbox", account="acct", owner="Orb", session_date="2026-03-09", bar_ts=100,
        action="EXIT", leg_id="exit", ordinal=1, symbol=SYM_25000, exchange="NFO",
        product="MIS", order_action="SELL", pricetype="LIMIT", qty=65,
        limit_price=Decimal("109.00"), trigger_price=Decimal("0"),
        expiry="2026-03-10", strike=Decimal("25000"), opt_type="CE",
        reserved_amount=Decimal("0"), now_ns=1, check_unresolved_exit=True,
    )
    with pytest.raises(UnresolvedStateError):
        ledger.reserve_intent(
            env="sandbox", account="acct", owner="Orb", session_date="2026-03-09", bar_ts=101,
            action="EXIT", leg_id="exit", ordinal=2, symbol=SYM_25000, exchange="NFO",
            product="MIS", order_action="SELL", pricetype="LIMIT", qty=65,
            limit_price=Decimal("108.50"), trigger_price=Decimal("0"),
            expiry="2026-03-10", strike=Decimal("25000"), opt_type="CE",
            reserved_amount=Decimal("0"), now_ns=2, check_unresolved_exit=True,
        )


def test_p0_kill_switch_missing_exit_price_preserves_stop_and_cancels_pending_entry(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    stop_oid = st["order_id"]

    # Also open an unfilled pending BUY for Ema on a second contract (must still be cancelled!).
    server.auto_fill = False
    ema_entry = disp.enter(_req("Ema", symbol=SYM_25050, strike=Decimal("25050"), qty=65, price=Decimal("90.00")))
    ema_oid = ema_entry["order_id"]

    ks = disp.trigger_kill_switch(AT.date().isoformat(), prices={}, bar_ts=int(AT.timestamp()) + 60)
    assert ks["halted_reason"] == "KILL_SWITCH"
    # Protective SL for Orb MUST remain active; Ema's unfilled BUY MUST be cancelled.
    assert server.orders[stop_oid]["order_status"] == "trigger pending"
    assert server.orders[ema_oid]["order_status"] == "cancelled"
    assert len([o for o in server.orders.values() if o["pricetype"] == "LIMIT" and o["action"] == "SELL"]) == 0
    assert any(r["owner"] == "Orb" and r["status"] == "missing_exit_price" for r in ks["exits"])


def test_p0_invalid_exit_price_preserves_active_stop(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    stop_oid = st["order_id"]

    with pytest.raises(ValidationError):
        disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.03"), bar_ts=int(AT.timestamp()) + 60)
    assert server.orders[stop_oid]["order_status"] == "trigger pending"
    assert server.count_calls("/api/v1/cancelorder") == 0

    ks = disp.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("0")}, bar_ts=int(AT.timestamp()) + 61)
    assert server.orders[stop_oid]["order_status"] == "trigger pending"
    assert any(r["owner"] == "Orb" and r["status"] == "invalid_exit_price" for r in ks["exits"])
    assert server.count_calls("/api/v1/cancelorder") == 0


def test_p0_lost_stop_ack_blocks_overlapping_exit_and_duplicate_stop(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()

    # Stop reaches broker (trigger pending), but ACK is lost.
    server.lose_next_place_ack = True
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    assert st["status"] == "unknown"

    # Neither sync_stop nor exit_owner nor kill switch may send an overlapping SELL.
    st2 = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 11)
    assert st2["status"] == "stop_pending_reconcile"
    ex = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 60)
    assert ex["status"] == "stop_pending_reconcile"
    ks = disp.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("108.00")}, bar_ts=int(AT.timestamp()) + 61)
    assert ks["unresolved_unknown"] == ["Orb"]
    assert any(r["status"] == "stop_pending_reconcile" for r in ks["exits"])
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1


def test_p0_restart_with_unknown_stop_reconciles_before_exit(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    server.lose_next_place_ack = True
    assert disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)["status"] == "unknown"
    stop_oid = next(oid for oid, o in server.orders.items() if o["pricetype"] == "SL")

    # Restart before reconcile: exit must stay blocked until broker SL is bound.
    restarted = _make_dispatcher(tmp_path, server)
    assert restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 60)["status"] == "stop_pending_reconcile"
    assert len([o for o in server.orders.values() if o["action"] == "SELL"]) == 1

    # Reconcile binds the SL order; now exit cancels SL first and places one SELL 65 exit.
    rec = restarted.reconcile()
    assert rec["ok"] is True
    ex = restarted.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 61)
    assert ex["status"] == "exit_sent" and ex["qty"] == 65
    assert server.orders[stop_oid]["order_status"] == "cancelled"
    assert len([o for o in server.orders.values() if o["pricetype"] == "LIMIT" and o["action"] == "SELL"]) == 1


def test_p0_rate_limit_exhaustion_during_shutdown_preserves_stop(tmp_path: Path) -> None:
    clock = FakeClock()
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server, max_orders_per_second=2, clock=clock)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    stop_oid = st["order_id"]

    # Both rate slots are already used in this 1-second window.
    ks = disp.trigger_kill_switch(AT.date().isoformat(), prices={SYM_25000: Decimal("108.00")}, bar_ts=int(AT.timestamp()) + 60)
    assert server.orders[stop_oid]["order_status"] == "trigger pending"
    assert any(r["owner"] == "Orb" and r["status"] == "rate_limited" for r in ks["exits"])
    assert server.count_calls("/api/v1/cancelorder") == 0

    # Even with only 1 slot free (enough for cancel, NOT enough for replacement exit), preserve stop!
    clock.advance_ms(1000)
    disp.ledger.consume_rate_slot(clock(), 2)
    ex = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 61)
    assert ex["status"] == "rate_limited"
    assert server.orders[stop_oid]["order_status"] == "trigger pending"
    assert server.count_calls("/api/v1/cancelorder") == 0

    # After full window opens (2 slots free), exit cancels stop and submits SELL 65 cleanly.
    clock.advance_ms(1000)
    ex_ok = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 62)
    assert ex_ok["status"] == "exit_sent" and ex_ok["qty"] == 65
    assert server.orders[stop_oid]["order_status"] == "cancelled"


def test_p0_late_stop_fill_during_cancellation_prevents_oversell(tmp_path: Path) -> None:
    server = FakeOpenAlgoServer(auto_fill=True)
    disp = _make_dispatcher(tmp_path, server)
    disp.enter(_req("Orb", qty=65, price=Decimal("110.00")))
    disp.reconcile()
    st = disp.sync_stop("Orb", AT.date().isoformat(), SYM_25000, Decimal("95.00"), Decimal("94.00"), bar_ts=int(AT.timestamp()) + 10)
    stop_oid = st["order_id"]

    # Simulate stop filling right before cancel executes (cancel returns 200 without overwriting complete).
    server.inject_fill(stop_oid, 65, price=94.50, trade_id="STOP_LATE_FILL")
    ex = disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 60)
    assert ex["status"] == "cancel_pending"
    assert len([o for o in server.orders.values() if o["pricetype"] == "LIMIT" and o["action"] == "SELL"]) == 0

    rec = disp.reconcile()
    assert rec["ok"] is True
    assert disp.ledger.owner_position("sandbox", "dhan_sandbox_1", "Orb", AT.date().isoformat(), SYM_25000, "NFO", "MIS") == 0
    assert server.net_qty(SYM_25000) == 0
    assert disp.exit_owner("Orb", AT.date().isoformat(), SYM_25000, Decimal("108.00"), bar_ts=int(AT.timestamp()) + 61)["status"] == "already_flat"


