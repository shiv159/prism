"""Sandbox-only Direct OpenAlgo execution adapter (Phase 4 offline implementation).

Enforces exact dated contract identity, Decimal tick validation, lot-size checks,
LIMIT default (no MARKET unless explicitly allowed), F&O product rules (no CNC),
single-writer FileLock + thread lock, short SQLite WAL transactions strictly
outside HTTP I/O, per-strategy fill attribution on netted broker positions,
cancel-before-exit stop protection, idempotent book reconciliation, daily loss
caps, durable kill switch, and square-off deadline freezing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
from pathlib import Path
import re
import threading
import time
from typing import Callable, Literal

from prism.core.decisions import is_entry_window_open, parse_hhmm, ts_to_ist_date, validate_cutoffs
from prism.live.direct_ledger import (
    ACCOUNT_SENTINEL,
    TERMINAL_BROKER_STATUSES,
    DirectLedger,
    DuplicateIntentError,
    HaltedError,
    InsufficientCapitalError,
    RateLimitError,
    UnresolvedStateError,
)
from prism.live.oa import OpenAlgoGateway, SandboxBlockedError
from prism.lock import FileLock

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_OPTION_SYMBOL_RE = re.compile(r"^([A-Z]+)(\d{2}[A-Z]{3}\d{2})(\d+(?:\.\d+)?)(CE|PE)$")
_FNO_EXCHANGES = frozenset({"NFO", "BFO", "MCX", "CDS", "BCD"})


class ValidationError(ValueError):
    """Raised when an OrderRequest violates contract, price, tick, lot, or product rules."""


@dataclass(frozen=True)
class OrderRequest:
    owner: str
    session_date: str
    bar_ts: int
    underlying: str
    expiry: date
    strike: Decimal
    opt_type: Literal["CE", "PE"]
    symbol: str
    exchange: str
    product: str
    pricetype: str
    qty: int
    lot_size: int
    tick_size: Decimal = Decimal("0.05")
    price: Decimal | None = None
    trigger_price: Decimal | None = None
    ordinal: int = 0
    allow_market: bool = False


def _is_multiple(value: Decimal, step: Decimal) -> bool:
    if step <= Decimal("0"):
        return False
    return (value % step) == Decimal("0")


def _validate_decimal_price(value: Decimal | None, tick_size: Decimal, label: str) -> Decimal:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        raise ValidationError(f"{label} must be a finite Decimal, got {value!r}")
    if value <= Decimal("0"):
        raise ValidationError(f"{label} must be positive, got {value}")
    if not _is_multiple(value, tick_size):
        raise ValidationError(f"{label} {value} is not an exact multiple of tick_size {tick_size}")
    return value


def _validate_symbol_identity(req: OrderRequest) -> None:
    sym = req.symbol.strip().upper()
    m = _OPTION_SYMBOL_RE.fullmatch(sym)
    if m is None:
        raise ValidationError(f"Invalid option symbol format: {req.symbol!r}")
    sym_u, sym_exp, sym_strike, sym_side = m.groups()
    expected_exp = req.expiry.strftime("%d%b%y").upper()
    if sym_u != req.underlying.strip().upper():
        raise ValidationError(f"Symbol underlying {sym_u!r} != {req.underlying!r}")
    if sym_exp != expected_exp:
        raise ValidationError(f"Symbol expiry {sym_exp!r} != {expected_exp!r}")
    if Decimal(sym_strike) != req.strike:
        raise ValidationError(f"Symbol strike {sym_strike} != {req.strike}")
    if sym_side != req.opt_type.strip().upper():
        raise ValidationError(f"Symbol option type {sym_side!r} != {req.opt_type!r}")


def _validate_request(req: OrderRequest) -> tuple[Decimal, Decimal]:
    if not req.owner or not req.owner.strip():
        raise ValidationError("owner must be non-empty")
    exch = req.exchange.strip().upper()
    prod = req.product.strip().upper()
    if prod not in ("MIS", "NRML", "CNC"):
        raise ValidationError(f"Unsupported product {req.product!r}")
    if exch in _FNO_EXCHANGES and prod == "CNC":
        raise ValidationError("CNC is forbidden on F&O exchanges; use MIS or NRML")
    if req.lot_size <= 0 or not isinstance(req.qty, int) or isinstance(req.qty, bool):
        raise ValidationError("qty must be a positive integer and lot_size > 0")
    if req.qty <= 0 or req.qty % req.lot_size != 0:
        raise ValidationError(f"qty {req.qty} must be a positive multiple of lot_size {req.lot_size}")
    if not isinstance(req.tick_size, Decimal) or req.tick_size <= Decimal("0"):
        raise ValidationError(f"tick_size must be a positive Decimal, got {req.tick_size!r}")
    _validate_symbol_identity(req)

    ptype = req.pricetype.strip().upper()
    if ptype == "MARKET":
        if not req.allow_market:
            raise ValidationError("MARKET orders refused by default; use LIMIT or pass allow_market=True")
        if req.price is None or not isinstance(req.price, Decimal) or not req.price.is_finite() or req.price <= Decimal("0"):
            raise ValidationError("unpriced MARKET order refused; supply a positive price bound for capital reservation")
        return req.price, Decimal("0")
    if ptype == "LIMIT":
        px = _validate_decimal_price(req.price, req.tick_size, "price")
        return px, Decimal("0")
    if ptype == "SL":
        px = _validate_decimal_price(req.price, req.tick_size, "price")
        trig = _validate_decimal_price(req.trigger_price, req.tick_size, "trigger_price")
        return px, trig
    if ptype == "SL-M":
        if not req.allow_market:
            raise ValidationError("SL-M refused by default; use SL with explicit limit price")
        if req.price is None or not isinstance(req.price, Decimal) or not req.price.is_finite() or req.price <= Decimal("0"):
            raise ValidationError("unpriced SL-M order refused; supply a positive price bound for capital reservation")
        trig = _validate_decimal_price(req.trigger_price, req.tick_size, "trigger_price")
        return req.price, trig
    raise ValidationError(f"Unsupported pricetype {req.pricetype!r}")


def _strategy_tag(owner: str) -> str:
    return f"prism:{owner}"


def _validate_order_rows(reply: object) -> list[dict]:
    if not isinstance(reply, dict) or reply.get("status") != "success":
        raise ValueError(f"orderbook returned non-success envelope: {type(reply).__name__}")
    data = reply.get("data")
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        rows = data["orders"]
    elif isinstance(data, list):
        rows = data
    else:
        raise ValueError("orderbook response missing valid orders list")
    if not all(isinstance(r, dict) for r in rows):
        raise ValueError("orderbook rows must be objects")
    return rows


def _validate_list_book(reply: object, name: str) -> list[dict]:
    if not isinstance(reply, dict) or reply.get("status") != "success":
        raise ValueError(f"{name} returned non-success envelope: {type(reply).__name__}")
    data = reply.get("data")
    if not isinstance(data, list):
        raise ValueError(f"{name} response missing valid list data")
    if not all(isinstance(r, dict) for r in data):
        raise ValueError(f"{name} rows must be objects")
    return data


def _is_explicit_rejection(http_code: int, body: dict) -> bool:
    if http_code in (400, 403, 422):
        return not body.get("orderid")
    return False


class DirectDispatcher:
    """Sandbox-only exact-contract Direct OpenAlgo executor with durable reconciliation."""

    def __init__(
        self,
        gateway: OpenAlgoGateway,
        ledger: DirectLedger,
        *,
        lock_path: Path | str,
        account: str,
        capital: Decimal,
        max_daily_loss: Decimal,
        env: Literal["sandbox"] = "sandbox",
        max_orders_per_second: int = 8,
        entry_until: str = "15:00",
        exit_at: str = "15:05",
        square_off_cutoff: str = "15:10",
        tick_size: Decimal = Decimal("0.05"),
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if env != "sandbox" or gateway.expected_mode != "sandbox":
            raise SandboxBlockedError("DirectDispatcher only permits sandbox mode")
        if capital <= Decimal("0") or max_daily_loss <= Decimal("0"):
            raise ValueError("capital and max_daily_loss must be positive")
        if max_orders_per_second < 1:
            raise ValueError("max_orders_per_second must be >= 1")
        self._exit_time, self._cutoff_time = validate_cutoffs(
            exit_at, square_off_cutoff, entry_until=entry_until
        )
        self._entry_until = parse_hhmm(entry_until, "entry_until")
        self.gateway = gateway
        self.ledger = ledger
        self.lock_path = Path(lock_path)
        self.account = account
        self.capital = capital
        self.max_daily_loss = max_daily_loss
        self.env = env
        self.max_orders_per_second = int(max_orders_per_second)
        self.tick_size = tick_size
        self._clock_ns = clock_ns
        self._thread_lock = threading.Lock()
        self._seq_lock = threading.Lock()
        self._ordinal_seq = 0

    def _next_ordinal(self) -> int:
        with self._seq_lock:
            self._ordinal_seq += 1
            return self._ordinal_seq

    def _now_ns(self) -> int:
        return int(self._clock_ns())

    def enter(self, req: OrderRequest) -> dict:
        limit_px, trig_px = _validate_request(req)
        if ts_to_ist_date(req.bar_ts) != req.session_date:
            return {"status": "rejected_local", "owner": req.owner, "reason": "session_date_mismatch"}
        if not is_entry_window_open(req.bar_ts, self._entry_until):
            return {"status": "rejected_local", "owner": req.owner, "reason": "outside_entry_window"}
        with self._thread_lock, FileLock(self.lock_path):
            # HTTP mode check runs strictly OUTSIDE any SQLite write transaction.
            self.gateway.require_mode()

            now_ns = self._now_ns()
            reserved = limit_px * Decimal(req.qty)
            try:
                intent_id = self.ledger.reserve_intent(
                    env=self.env,
                    account=self.account,
                    owner=req.owner,
                    session_date=req.session_date,
                    bar_ts=req.bar_ts,
                    action="ENTRY",
                    leg_id="entry",
                    ordinal=req.ordinal,
                    symbol=req.symbol.upper(),
                    exchange=req.exchange.upper(),
                    product=req.product.upper(),
                    order_action="BUY",
                    pricetype=req.pricetype.upper(),
                    qty=req.qty,
                    limit_price=limit_px,
                    trigger_price=trig_px,
                    expiry=req.expiry.isoformat(),
                    strike=req.strike,
                    opt_type=req.opt_type.upper(),
                    reserved_amount=reserved,
                    now_ns=now_ns,
                    check_halt=True,
                    check_unresolved_entry=True,
                    capital=self.capital,
                    max_orders_per_second=self.max_orders_per_second,
                )
            except DuplicateIntentError as exc:
                return {"status": "duplicate_ignored", "owner": req.owner, "reason": str(exc)}
            except HaltedError as exc:
                return {"status": "halted", "owner": req.owner, "reason": str(exc)}
            except UnresolvedStateError as exc:
                return {"status": "blocked_unresolved", "owner": req.owner, "reason": str(exc)}
            except InsufficientCapitalError as exc:
                return {"status": "rejected_local", "owner": req.owner, "reason": "insufficient_capital", "detail": str(exc)}
            except RateLimitError:
                raise

            try:
                code, reply = self.gateway.place_order(
                    strategy=_strategy_tag(req.owner),
                    symbol=req.symbol.upper(),
                    exchange=req.exchange.upper(),
                    action="BUY",
                    quantity=req.qty,
                    pricetype=req.pricetype.upper(),
                    product=req.product.upper(),
                    price=float(limit_px),
                    trigger_price=float(trig_px),
                )
            except Exception as exc:
                self.ledger.mark_status(
                    intent_id, "UNKNOWN", error=type(exc).__name__, now_ns=self._now_ns()
                )
                return {
                    "status": "unknown",
                    "owner": req.owner,
                    "intent_id": intent_id,
                    "error": type(exc).__name__,
                }

            order_id = reply.get("orderid") if isinstance(reply, dict) else None
            if code < 400 and reply.get("status") == "success" and order_id:
                self.ledger.mark_sent(
                    intent_id, str(order_id), role="ENTRY", broker_status="open", now_ns=self._now_ns()
                )
                return {
                    "status": "sent",
                    "owner": req.owner,
                    "intent_id": intent_id,
                    "order_id": str(order_id),
                    "symbol": req.symbol.upper(),
                    "qty": req.qty,
                }

            if _is_explicit_rejection(code, reply):
                msg = str(reply.get("message", "rejected"))[:200]
                self.ledger.mark_status(
                    intent_id,
                    "REJECTED",
                    error=msg,
                    release_reservation=True,
                    now_ns=self._now_ns(),
                )
                return {"status": "rejected", "owner": req.owner, "intent_id": intent_id, "reason": msg}

            self.ledger.mark_status(
                intent_id, "UNKNOWN", error=f"http_{code}", now_ns=self._now_ns()
            )
            return {"status": "unknown", "owner": req.owner, "intent_id": intent_id}

    def sync_stop(
        self,
        owner: str,
        session_date: str,
        symbol: str,
        trigger_price: Decimal,
        limit_price: Decimal,
        *,
        bar_ts: int,
        exchange: str = "NFO",
        product: str = "MIS",
    ) -> dict:
        trig = _validate_decimal_price(trigger_price, self.tick_size, "trigger_price")
        lim = _validate_decimal_price(limit_price, self.tick_size, "limit_price")
        sym = symbol.upper()
        exch = exchange.upper()
        prod = product.upper()
        if exch in _FNO_EXCHANGES and prod == "CNC":
            raise ValidationError("CNC is forbidden on F&O exchanges")

        with self._thread_lock, FileLock(self.lock_path):
            self.gateway.require_mode()
            exit_state = self.ledger.active_exit_summary(
                self.env, self.account, owner, session_date, sym, exch, prod
            )
            if exit_state["working_exits"] or exit_state["pending_exit_intents"]:
                return {
                    "status": "exit_already_working",
                    "owner": owner,
                    "symbol": sym,
                    "pending_exit_qty": exit_state["pending_exit_qty"],
                }
            filled_qty = self.ledger.owner_position(
                self.env, self.account, owner, session_date, sym, exch, prod
            )
            if filled_qty <= 0:
                return {"status": "flat", "owner": owner, "qty": 0}

            unresolved_stops = [
                u
                for u in self.ledger.unresolved_intents_for_owner(
                    self.env, self.account, owner, session_date, sym, exch, prod, action="STOP"
                )
                if u["order_id"] is None or u["status"] in ("RESERVED", "UNKNOWN")
            ]
            if unresolved_stops:
                return {"status": "stop_pending_reconcile", "owner": owner, "symbol": sym}

            existing_stops = self.ledger.active_orders_for_owner(
                self.env, self.account, owner, session_date, sym, role="STOP"
            )
            if existing_stops:
                stop = existing_stops[0]
                if self.ledger.intent_status(stop["intent_id"]) == "STOP_PENDING":
                    return {"status": "stop_pending", "order_id": stop["order_id"]}
                cur_qty = int(stop["requested_qty"])
                cur_trig = Decimal(stop["trigger_price"])
                cur_lim = Decimal(stop["price"])
                if cur_qty == filled_qty and cur_trig == trig and cur_lim == lim:
                    return {"status": "stop_unchanged", "order_id": stop["order_id"], "qty": filled_qty}
                self.ledger.consume_rate_slot(self._now_ns(), self.max_orders_per_second)
                try:
                    code, reply = self.gateway.modify_order(
                        order_id=stop["order_id"],
                        strategy=_strategy_tag(owner),
                        symbol=sym,
                        exchange=exch,
                        action="SELL",
                        quantity=filled_qty,
                        pricetype="SL",
                        product=prod,
                        price=float(lim),
                        trigger_price=float(trig),
                    )
                except Exception as exc:
                    self.ledger.mark_status(
                        stop["intent_id"], "STOP_PENDING", error=type(exc).__name__, now_ns=self._now_ns()
                    )
                    return {"status": "stop_pending", "order_id": stop["order_id"]}
                if code < 400 and reply.get("status") == "success":
                    self.ledger.update_order_terms(
                        stop["order_id"],
                        requested_qty=filled_qty,
                        price=lim,
                        trigger_price=trig,
                        now_ns=self._now_ns(),
                    )
                    return {"status": "stop_modified", "order_id": stop["order_id"], "qty": filled_qty}
                self.ledger.mark_status(
                    stop["intent_id"], "STOP_PENDING", error=f"modify_http_{code}", now_ns=self._now_ns()
                )
                return {"status": "stop_pending", "order_id": stop["order_id"]}

            m = _OPTION_SYMBOL_RE.fullmatch(sym)
            if m is None:
                raise ValidationError(f"Invalid option symbol: {sym!r}")
            _, exp_tok, strike_tok, side_tok = m.groups()
            exp_iso = datetime.strptime(exp_tok, "%d%b%y").date().isoformat()
            intent_id = self.ledger.reserve_intent(
                env=self.env,
                account=self.account,
                owner=owner,
                session_date=session_date,
                bar_ts=bar_ts,
                action="STOP",
                leg_id="stop",
                ordinal=self._next_ordinal(),
                symbol=sym,
                exchange=exch,
                product=prod,
                order_action="SELL",
                pricetype="SL",
                qty=filled_qty,
                limit_price=lim,
                trigger_price=trig,
                expiry=exp_iso,
                strike=Decimal(strike_tok),
                opt_type=side_tok,
                reserved_amount=Decimal("0"),
                now_ns=self._now_ns(),
                max_orders_per_second=self.max_orders_per_second,
            )
            try:
                code, reply = self.gateway.place_order(
                    strategy=_strategy_tag(owner),
                    symbol=sym,
                    exchange=exch,
                    action="SELL",
                    quantity=filled_qty,
                    pricetype="SL",
                    product=prod,
                    price=float(lim),
                    trigger_price=float(trig),
                )
            except Exception as exc:
                self.ledger.mark_status(intent_id, "UNKNOWN", error=type(exc).__name__, now_ns=self._now_ns())
                return {"status": "unknown", "intent_id": intent_id}
            oid = reply.get("orderid") if isinstance(reply, dict) else None
            if code < 400 and reply.get("status") == "success" and oid:
                self.ledger.mark_sent(
                    intent_id, str(oid), role="STOP", broker_status="trigger pending", now_ns=self._now_ns()
                )
                return {"status": "stop_placed", "order_id": str(oid), "qty": filled_qty}
            self.ledger.mark_status(intent_id, "UNKNOWN", error=f"stop_http_{code}", now_ns=self._now_ns())
            return {"status": "unknown", "intent_id": intent_id}

    def exit_owner(
        self,
        owner: str,
        session_date: str,
        symbol: str,
        limit_price: Decimal | None,
        *,
        bar_ts: int,
        exchange: str = "NFO",
        product: str = "MIS",
    ) -> dict:
        """Exit strictly this owner's uncovered filled qty. Never calls closeposition.

        Cancels unfilled ENTRY orders independently without needing an exit price.
        Validates exit price, unresolved STOP/ENTRY state, and rate-limit headroom
        BEFORE cancelling any protective STOP, and confirms cancel status via
        order_status before submitting the replacement SELL exit.
        """
        sym = symbol.upper()
        exch = exchange.upper()
        prod = product.upper()
        if exch in _FNO_EXCHANGES and prod == "CNC":
            raise ValidationError("CNC is forbidden on F&O exchanges")

        with self._thread_lock, FileLock(self.lock_path):
            self.gateway.require_mode()
            remaining = self.ledger.owner_position(
                self.env, self.account, owner, session_date, sym, exch, prod
            )
            exit_state = self.ledger.active_exit_summary(
                self.env, self.account, owner, session_date, sym, exch, prod
            )
            if exit_state["working_exits"]:
                pending_exit_qty = exit_state["pending_exit_qty"]
                return {
                    "status": "exit_already_working",
                    "owner": owner,
                    "symbol": sym,
                    "remaining_qty": remaining,
                    "pending_exit_qty": pending_exit_qty,
                    "uncovered_qty": max(0, remaining - pending_exit_qty),
                    "working_order_ids": [o["order_id"] for o in exit_state["working_exits"]],
                }
            if exit_state["pending_exit_intents"]:
                return {
                    "status": "exit_pending_reconcile",
                    "owner": owner,
                    "symbol": sym,
                }

            # 1. Cancel working ENTRY remainders independently (needs no exit price, leaves STOP intact).
            working_entries = self.ledger.active_orders_for_owner(
                self.env, self.account, owner, session_date, sym, role="ENTRY"
            )
            if working_entries:
                for order in working_entries:
                    if self.ledger.intent_status(order["intent_id"]) == "STOP_PENDING":
                        continue
                    try:
                        self.ledger.consume_rate_slot(self._now_ns(), self.max_orders_per_second)
                    except RateLimitError:
                        return {
                            "status": "rate_limited",
                            "owner": owner,
                            "symbol": sym,
                            "stop_preserved": True,
                        }
                    self.ledger.mark_status(order["intent_id"], "STOP_PENDING", now_ns=self._now_ns())
                    try:
                        self.gateway.cancel_order(
                            order_id=order["order_id"], strategy=_strategy_tag(owner)
                        )
                    except Exception as exc:
                        self.ledger.mark_status(
                            order["intent_id"],
                            "STOP_PENDING",
                            error=type(exc).__name__,
                            now_ns=self._now_ns(),
                        )
                return {"status": "cancel_pending", "owner": owner, "symbol": sym}

            # 2. Block before touching STOPs if any ENTRY or STOP intent is unbound/unknown.
            unresolved_entries = [
                u
                for u in self.ledger.unresolved_intents_for_owner(
                    self.env, self.account, owner, session_date, sym, exch, prod, action="ENTRY"
                )
                if u["order_id"] is None or u["status"] in ("UNKNOWN", "RESERVED")
            ]
            if unresolved_entries:
                return {"status": "entry_pending_reconcile", "owner": owner, "symbol": sym}

            unresolved_stops = [
                u
                for u in self.ledger.unresolved_intents_for_owner(
                    self.env, self.account, owner, session_date, sym, exch, prod, action="STOP"
                )
                if u["order_id"] is None or u["status"] in ("RESERVED", "UNKNOWN")
            ]
            if unresolved_stops:
                return {"status": "stop_pending_reconcile", "owner": owner, "symbol": sym}

            working_stops = self.ledger.active_orders_for_owner(
                self.env, self.account, owner, session_date, sym, role="STOP"
            )
            if remaining <= 0 and not working_stops:
                return {"status": "already_flat", "owner": owner, "qty": 0}

            # 3. Validate replacement exit price AND rate-limit budget BEFORE cancelling any STOP.
            lim: Decimal | None = None
            if remaining > 0:
                if limit_price is None:
                    return {
                        "status": "missing_exit_price",
                        "owner": owner,
                        "symbol": sym,
                        "qty": remaining,
                        "stop_preserved": bool(working_stops),
                    }
                lim = _validate_decimal_price(limit_price, self.tick_size, "limit_price")
                needed_slots = len(working_stops) + 1
                free_slots = self.ledger.available_rate_slots(
                    self._now_ns(), self.max_orders_per_second
                )
                if free_slots < needed_slots:
                    return {
                        "status": "rate_limited",
                        "owner": owner,
                        "symbol": sym,
                        "stop_preserved": bool(working_stops),
                    }

            # 4. Cancel working protective STOPs and confirm terminal cancel with zero new fills.
            if working_stops:
                cancel_pending = False
                for order in working_stops:
                    if self.ledger.intent_status(order["intent_id"]) == "STOP_PENDING":
                        cancel_pending = True
                        continue
                    try:
                        self.ledger.consume_rate_slot(self._now_ns(), self.max_orders_per_second)
                    except RateLimitError:
                        return {
                            "status": "rate_limited",
                            "owner": owner,
                            "symbol": sym,
                            "stop_preserved": True,
                        }
                    self.ledger.mark_status(order["intent_id"], "STOP_PENDING", now_ns=self._now_ns())
                    try:
                        code, reply = self.gateway.cancel_order(
                            order_id=order["order_id"], strategy=_strategy_tag(owner)
                        )
                    except Exception as exc:
                        cancel_pending = True
                        self.ledger.mark_status(
                            order["intent_id"],
                            "STOP_PENDING",
                            error=type(exc).__name__,
                            now_ns=self._now_ns(),
                        )
                        continue
                    if not (code < 400 and reply.get("status") == "success"):
                        cancel_pending = True
                        continue
                    # Confirm broker state so a late stop fill during cancellation never causes oversell.
                    try:
                        status_reply = self.gateway.order_status(
                            order_id=order["order_id"], strategy=_strategy_tag(owner)
                        )
                        sdata = status_reply.get("data") if isinstance(status_reply, dict) else None
                    except Exception:
                        cancel_pending = True
                        continue
                    b_status = str((sdata or {}).get("order_status", "")).strip().lower()
                    b_filled = int(float((sdata or {}).get("filled_quantity", -1)))
                    if b_status == "cancelled" and b_filled == int(order["filled_qty"]):
                        self.ledger.update_order_broker_status(
                            order["order_id"],
                            "cancelled",
                            filled_qty=b_filled,
                            now_ns=self._now_ns(),
                        )
                    else:
                        cancel_pending = True
                if cancel_pending:
                    return {"status": "cancel_pending", "owner": owner, "symbol": sym}

            remaining = self.ledger.owner_position(
                self.env, self.account, owner, session_date, sym, exch, prod
            )
            if remaining <= 0:
                return {"status": "already_flat", "owner": owner, "qty": 0}
            assert lim is not None

            m = _OPTION_SYMBOL_RE.fullmatch(sym)
            if m is None:
                raise ValidationError(f"Invalid option symbol: {sym!r}")
            _, exp_tok, strike_tok, side_tok = m.groups()
            exp_iso = datetime.strptime(exp_tok, "%d%b%y").date().isoformat()
            try:
                intent_id = self.ledger.reserve_intent(
                    env=self.env,
                    account=self.account,
                    owner=owner,
                    session_date=session_date,
                    bar_ts=bar_ts,
                    action="EXIT",
                    leg_id="exit",
                    ordinal=self._next_ordinal(),
                    symbol=sym,
                    exchange=exch,
                    product=prod,
                    order_action="SELL",
                    pricetype="LIMIT",
                    qty=remaining,
                    limit_price=lim,
                    trigger_price=Decimal("0"),
                    expiry=exp_iso,
                    strike=Decimal(strike_tok),
                    opt_type=side_tok,
                    reserved_amount=Decimal("0"),
                    now_ns=self._now_ns(),
                    check_unresolved_exit=True,
                    max_orders_per_second=self.max_orders_per_second,
                )
            except UnresolvedStateError:
                return {"status": "exit_pending_reconcile", "owner": owner, "symbol": sym}
            except RateLimitError:
                return {"status": "rate_limited", "owner": owner, "symbol": sym}
            try:
                code, reply = self.gateway.place_order(
                    strategy=_strategy_tag(owner),
                    symbol=sym,
                    exchange=exch,
                    action="SELL",
                    quantity=remaining,
                    pricetype="LIMIT",
                    product=prod,
                    price=float(lim),
                )
            except Exception as exc:
                self.ledger.mark_status(intent_id, "UNKNOWN", error=type(exc).__name__, now_ns=self._now_ns())
                return {"status": "unknown", "owner": owner, "intent_id": intent_id}
            oid = reply.get("orderid") if isinstance(reply, dict) else None
            if code < 400 and reply.get("status") == "success" and oid:
                self.ledger.mark_sent(
                    intent_id, str(oid), role="EXIT", broker_status="open", now_ns=self._now_ns()
                )
                return {"status": "exit_sent", "owner": owner, "order_id": str(oid), "qty": remaining}
            self.ledger.mark_status(intent_id, "UNKNOWN", error=f"exit_http_{code}", now_ns=self._now_ns())
            return {"status": "unknown", "owner": owner, "intent_id": intent_id}

    def reconcile(self, session_date: str | None = None) -> dict:
        """Read orderbook, tradebook, positionbook and reconcile owned fills & net exposure."""
        with self._thread_lock, FileLock(self.lock_path):
            self.gateway.require_mode()
            if session_date is None:
                session_date = datetime.now(_IST).date().isoformat()
                with self.ledger._connect() as con:
                    row = con.execute(
                        "SELECT MAX(session_date) AS d FROM intents WHERE env=? AND account=?",
                        (self.env, self.account),
                    ).fetchone()
                    if row and row["d"]:
                        session_date = str(row["d"])

            now_ns = self._now_ns()
            book_errors: list[str] = []
            ob_rows: list[dict] = []
            tb_rows: list[dict] = []
            pb_rows: list[dict] = []
            try:
                ob_rows = _validate_order_rows(self.gateway.orderbook())
            except Exception as exc:
                book_errors.append(f"orderbook:{type(exc).__name__}:{exc}")
            try:
                tb_rows = _validate_list_book(self.gateway.tradebook(), "tradebook")
            except Exception as exc:
                book_errors.append(f"tradebook:{type(exc).__name__}:{exc}")
            try:
                pb_rows = _validate_list_book(self.gateway.positionbook(), "positionbook")
            except Exception as exc:
                book_errors.append(f"positionbook:{type(exc).__name__}:{exc}")
            if book_errors:
                self.ledger.halt_owner(
                    self.env, self.account, ACCOUNT_SENTINEL, session_date, "RECONCILE_BOOK_ERROR", now_ns
                )
                return {
                    "ok": False,
                    "new_fills": 0,
                    "mismatches": [],
                    "halted_owners": {ACCOUNT_SENTINEL: ["RECONCILE_BOOK_ERROR"]},
                    "book_errors": book_errors,
                }

            halted: dict[str, list[str]] = {}

            # 1. Resolve UNKNOWN/RESERVED intents strictly by unique broker match.
            bound_ids = self.ledger.bound_order_ids()
            for unk in self.ledger.unknown_intents(self.env, self.account, session_date):
                expected_tag = _strategy_tag(unk["owner"])
                matches = [
                    o
                    for o in ob_rows
                    if str(o.get("orderid")) not in bound_ids
                    and str(o.get("strategy", "")) == expected_tag
                    and str(o.get("symbol", "")).upper() == unk["symbol"]
                    and str(o.get("exchange", "")).upper() == unk["exchange"]
                    and str(o.get("product", "")).upper() == unk["product"]
                    and str(o.get("action", "")).upper() == unk["order_action"]
                    and int(float(o.get("quantity", 0))) == int(unk["qty"])
                ]
                if len(matches) == 1:
                    m = matches[0]
                    oid = str(m["orderid"])
                    role = "ENTRY" if unk["action"] == "ENTRY" else ("STOP" if unk["action"] == "STOP" else "EXIT")
                    self.ledger.mark_sent(
                        unk["intent_id"],
                        oid,
                        role=role,
                        broker_status=str(m.get("order_status", "open")),
                        now_ns=now_ns,
                    )
                    bound_ids.add(oid)
                else:
                    self.ledger.halt_owner(
                        self.env, self.account, unk["owner"], session_date, "RECONCILE_MISMATCH", now_ns
                    )
                    halted.setdefault(unk["owner"], []).append("RECONCILE_MISMATCH")

            # 2. Ingest tradebook fills idempotently by (order_id, tradeid).
            new_fills = 0
            for tr in tb_rows:
                oid = str(tr.get("orderid", ""))
                tid = str(tr.get("tradeid", ""))
                if not oid or not tid:
                    continue
                qty = int(float(tr.get("quantity", 0)))
                px = Decimal(str(tr.get("average_price", tr.get("price", "0"))))
                if qty > 0 and self.ledger.record_fill(
                    order_id=oid, fill_key=tid, qty=qty, price=px, now_ns=now_ns
                ):
                    new_fills += 1

            # 3. Sync broker order statuses for all tracked orders (also clears STOP_PENDING if broker still active).
            by_oid = {str(o.get("orderid")): o for o in ob_rows if o.get("orderid") is not None}
            for order in self.ledger.all_orders(self.env, self.account, session_date):
                b = by_oid.get(order["order_id"])
                if b is None:
                    continue
                b_status = str(b.get("order_status", "")).strip().lower()
                filled = int(float(b.get("filled_quantity", 0)))
                avg_px = Decimal(str(b.get("average_price", "0")))
                intent_st = self.ledger.intent_status(order["intent_id"])
                if (
                    b_status in TERMINAL_BROKER_STATUSES
                    or filled != int(order["filled_qty"])
                    or intent_st == "STOP_PENDING"
                ):
                    self.ledger.update_order_broker_status(
                        order["order_id"],
                        b_status or order["broker_status"],
                        filled_qty=filled,
                        avg_price=avg_px if avg_px > 0 else None,
                        now_ns=now_ns,
                    )

            # 4. Reconcile summed owner positions against broker netted positionbook.
            open_map = self.ledger.all_open_positions(self.env, self.account, session_date)
            ledger_net: dict[tuple[str, str, str], int] = {}
            owners_by_sym: dict[tuple[str, str, str], set[str]] = {}
            for (owner, sym, exch, prod), (qty, _) in open_map.items():
                key = (sym, exch, prod)
                ledger_net[key] = ledger_net.get(key, 0) + qty
                owners_by_sym.setdefault(key, set()).add(owner)

            broker_net: dict[tuple[str, str, str], int] = {}
            for p in pb_rows:
                key = (
                    str(p.get("symbol", "")).upper(),
                    str(p.get("exchange", "")).upper(),
                    str(p.get("product", "")).upper(),
                )
                broker_net[key] = broker_net.get(key, 0) + int(float(p.get("quantity", 0)))

            mismatches: list[dict] = []
            for key in sorted(set(ledger_net) | set(broker_net)):
                l_qty = ledger_net.get(key, 0)
                b_qty = broker_net.get(key, 0)
                if l_qty != b_qty:
                    mismatches.append(
                        {"symbol": key[0], "exchange": key[1], "product": key[2], "ledger_qty": l_qty, "broker_qty": b_qty}
                    )
                    affected = owners_by_sym.get(key) or {ACCOUNT_SENTINEL}
                    for owner in affected:
                        self.ledger.halt_owner(
                            self.env, self.account, owner, session_date, "RECONCILE_MISMATCH", now_ns
                        )
                        halted.setdefault(owner, []).append("RECONCILE_MISMATCH")

            return {
                "ok": not halted and not mismatches,
                "new_fills": new_fills,
                "mismatches": mismatches,
                "halted_owners": halted,
                "book_errors": [],
            }

    def check_daily_loss(
        self,
        session_date: str,
        *,
        marks: dict[str, Decimal],
        mark_timestamps: dict[str, float] | None = None,
        now_ts: float | None = None,
        max_mark_age_s: float | None = None,
    ) -> dict:
        realized, unrealized, total, missing_marks, stale_marks = self.ledger.pnl_snapshot_detailed(
            self.env,
            self.account,
            session_date,
            marks,
            mark_timestamps=mark_timestamps,
            now_ts=now_ts,
            max_mark_age_s=max_mark_age_s,
        )
        if missing_marks or stale_marks:
            self.ledger.halt_owner(
                self.env, self.account, ACCOUNT_SENTINEL, session_date, "UNKNOWN_EXPOSURE", self._now_ns()
            )
            return {
                "halted": True,
                "reason": "UNKNOWN_EXPOSURE",
                "unknown_exposure": True,
                "missing_marks": missing_marks,
                "stale_marks": stale_marks,
                "realized": realized,
                "unrealized": None,
                "total": None,
            }
        if total <= -self.max_daily_loss:
            self.ledger.halt_owner(
                self.env, self.account, ACCOUNT_SENTINEL, session_date, "LOSS_LIMIT", self._now_ns()
            )
            return {
                "halted": True,
                "reason": "LOSS_LIMIT",
                "unknown_exposure": False,
                "missing_marks": [],
                "stale_marks": [],
                "realized": realized,
                "unrealized": unrealized,
                "total": total,
            }
        return {
            "halted": False,
            "reason": None,
            "unknown_exposure": False,
            "missing_marks": [],
            "stale_marks": [],
            "realized": realized,
            "unrealized": unrealized,
            "total": total,
        }

    def trigger_kill_switch(
        self,
        session_date: str,
        *,
        prices: dict[str, Decimal],
        bar_ts: int,
        reason: str = "KILL_SWITCH",
    ) -> dict:
        self.ledger.halt_owner(
            self.env, self.account, ACCOUNT_SENTINEL, session_date, reason, self._now_ns()
        )
        targets: set[tuple[str, str, str, str]] = set()
        for key, (qty, _) in self.ledger.all_open_positions(self.env, self.account, session_date).items():
            if qty > 0:
                targets.add(key)
        for order in self.ledger.all_active_orders(self.env, self.account, session_date):
            targets.add((order["owner"], order["symbol"], order["exchange"], order["product"]))

        unresolved_unknown = sorted(
            {str(u["owner"]) for u in self.ledger.unknown_intents(self.env, self.account, session_date)}
        )

        exits: list[dict] = []
        for owner, sym, exch, prod in sorted(targets):
            try:
                outcome = self.exit_owner(
                    owner,
                    session_date,
                    sym,
                    prices.get(sym),
                    bar_ts=bar_ts,
                    exchange=exch,
                    product=prod,
                )
            except ValidationError as exc:
                outcome = {
                    "status": "invalid_exit_price",
                    "owner": owner,
                    "symbol": sym,
                    "error": str(exc),
                }
            except RateLimitError:
                outcome = {
                    "status": "rate_limited",
                    "owner": owner,
                    "symbol": sym,
                    "stop_preserved": True,
                }
            exits.append(outcome)
        return {
            "halted_reason": reason,
            "exits": exits,
            "unresolved_unknown": unresolved_unknown,
        }

    def enforce_deadline(
        self,
        session_date: str,
        *,
        now_ist: datetime,
        prices: dict[str, Decimal],
    ) -> dict:
        t = now_ist.astimezone(_IST).time()
        bar_ts = int(now_ist.timestamp())
        if t >= self._exit_time:
            self.trigger_kill_switch(session_date, prices=prices, bar_ts=bar_ts, reason="SCHEDULE")
        unresolved = self.ledger.unresolved_owners(self.env, self.account, session_date)
        if t >= self._cutoff_time and unresolved:
            return {"status": "FREEZE", "unresolved_owners": unresolved}
        if unresolved:
            return {"status": "pending", "unresolved_owners": unresolved}
        return {"status": "flat", "unresolved_owners": []}
