"""Durable SQLite WAL ledger for the sandbox-only Direct OpenAlgo adapter.

Zero network I/O. Uses short transactions, NOT NULL composite identity keys,
Decimal text storage for exact prices/amounts, idempotent fill ingestion,
and a cross-process monotonic rate-limit event table.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Iterator

from prism.lock import FileLock

ACCOUNT_SENTINEL = "__ACCOUNT__"
UNRESOLVED_INTENT_STATUSES = ("RESERVED", "SENT", "UNKNOWN", "STOP_PENDING")
TERMINAL_BROKER_STATUSES = frozenset({"complete", "cancelled", "rejected"})
_WINDOW_NS = 1_000_000_000


class DuplicateIntentError(RuntimeError):
    """Raised when an identical logical decision key is already reserved."""


class UnresolvedStateError(RuntimeError):
    """Raised when an owner has an unresolved/in-flight/unknown intent."""


class HaltedError(RuntimeError):
    """Raised when the account or owner is durably halted."""


class RateLimitError(RuntimeError):
    """Raised when the shared rolling 1-second order cap would be exceeded."""


class InsufficientCapitalError(RuntimeError):
    """Raised when free account capital cannot cover the new entry reservation."""


def make_intent_id(
    env: str,
    account: str,
    owner: str,
    session_date: str,
    bar_ts: int,
    action: str,
    leg_id: str,
    ordinal: int,
) -> str:
    raw = f"{env}|{account}|{owner}|{session_date}|{int(bar_ts)}|{action}|{leg_id}|{int(ordinal)}"
    return sha256(raw.encode("utf-8")).hexdigest()[:24]


def _dec(value: str | Decimal | float | int | None) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


class DirectLedger:
    """SQLite WAL durable state store for DirectDispatcher."""

    def __init__(self, path: Path | str, *, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(
            str(self.path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        con.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        with closing(con):
            yield con

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            else:
                con.execute("COMMIT")

    def _init_schema(self) -> None:
        schema_lock = self.path.with_name(self.path.name + ".schema.lock")
        with FileLock(schema_lock):
            with self._connect() as con:
                mode = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if mode != "wal":
                    con.execute("PRAGMA journal_mode = WAL")
                con.execute("PRAGMA synchronous = FULL")
                con.executescript(
                """
                CREATE TABLE IF NOT EXISTS intents (
                    intent_id TEXT NOT NULL UNIQUE,
                    env TEXT NOT NULL,
                    account TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    bar_ts INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    leg_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    product TEXT NOT NULL,
                    order_action TEXT NOT NULL,
                    pricetype TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    limit_price TEXT NOT NULL,
                    trigger_price TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    strike TEXT NOT NULL,
                    opt_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    order_id TEXT,
                    parent_intent_id TEXT,
                    last_error TEXT,
                    created_ns INTEGER NOT NULL,
                    updated_ns INTEGER NOT NULL,
                    PRIMARY KEY (env, account, owner, session_date, bar_ts, action, leg_id, ordinal)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    intent_id TEXT NOT NULL REFERENCES intents(intent_id),
                    env TEXT NOT NULL,
                    account TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    product TEXT NOT NULL,
                    order_action TEXT NOT NULL,
                    role TEXT NOT NULL,
                    pricetype TEXT NOT NULL,
                    requested_qty INTEGER NOT NULL,
                    filled_qty INTEGER NOT NULL,
                    avg_price TEXT NOT NULL,
                    price TEXT NOT NULL,
                    trigger_price TEXT NOT NULL,
                    broker_status TEXT NOT NULL,
                    updated_ns INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fills (
                    order_id TEXT NOT NULL,
                    fill_key TEXT NOT NULL,
                    intent_id TEXT NOT NULL REFERENCES intents(intent_id),
                    env TEXT NOT NULL,
                    account TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    product TEXT NOT NULL,
                    order_action TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    price TEXT NOT NULL,
                    created_ns INTEGER NOT NULL,
                    PRIMARY KEY (order_id, fill_key)
                );

                CREATE TABLE IF NOT EXISTS cash_reservations (
                    intent_id TEXT PRIMARY KEY REFERENCES intents(intent_id),
                    env TEXT NOT NULL,
                    account TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    unit_price TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated_ns INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS owner_state (
                    env TEXT NOT NULL,
                    account TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    halted_reason TEXT,
                    updated_ns INTEGER NOT NULL,
                    PRIMARY KEY (env, account, owner, session_date)
                );

                CREATE TABLE IF NOT EXISTS rate_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ns INTEGER NOT NULL
                );
                """
                )

    def _require_not_halted(
        self, con: sqlite3.Connection, env: str, account: str, owner: str, session_date: str
    ) -> None:
        rows = con.execute(
            """
            SELECT owner, halted_reason FROM owner_state
            WHERE env = ? AND account = ? AND session_date = ?
              AND owner IN (?, ?) AND halted_reason IS NOT NULL
            """,
            (env, account, session_date, ACCOUNT_SENTINEL, owner),
        ).fetchall()
        if rows:
            reasons = ", ".join(f"{r['owner']}:{r['halted_reason']}" for r in rows)
            raise HaltedError(f"Blocked by durable halt ({reasons})")

    def _consume_rate_slot(
        self, con: sqlite3.Connection, now_ns: int, max_per_second: int
    ) -> None:
        cutoff = int(now_ns) - _WINDOW_NS
        con.execute("DELETE FROM rate_events WHERE ts_ns <= ?", (cutoff,))
        count = int(
            con.execute(
                "SELECT COUNT(*) FROM rate_events WHERE ts_ns > ? AND ts_ns <= ?",
                (cutoff, int(now_ns)),
            ).fetchone()[0]
        )
        if count >= int(max_per_second):
            raise RateLimitError(
                f"Order rate limit exceeded ({count}/{max_per_second} in rolling 1s window)"
            )
        con.execute("INSERT INTO rate_events (ts_ns) VALUES (?)", (int(now_ns),))

    def consume_rate_slot(self, now_ns: int, max_per_second: int) -> None:
        with self._txn() as con:
            self._consume_rate_slot(con, now_ns, max_per_second)

    def available_rate_slots(self, now_ns: int, max_per_second: int) -> int:
        cutoff = int(now_ns) - _WINDOW_NS
        with self._connect() as con:
            count = int(
                con.execute(
                    "SELECT COUNT(*) FROM rate_events WHERE ts_ns > ? AND ts_ns <= ?",
                    (cutoff, int(now_ns)),
                ).fetchone()[0]
            )
        return max(0, int(max_per_second) - count)

    def _owner_positions_map(
        self, con: sqlite3.Connection, env: str, account: str, session_date: str
    ) -> dict[tuple[str, str, str, str], tuple[int, Decimal]]:
        """Return {(owner, symbol, exchange, product): (signed_qty, avg_entry_price)}."""
        rows = con.execute(
            """
            SELECT owner, symbol, exchange, product, order_action, qty, price
            FROM fills
            WHERE env = ? AND account = ? AND session_date = ?
            ORDER BY created_ns ASC, rowid ASC
            """,
            (env, account, session_date),
        ).fetchall()
        pos: dict[tuple[str, str, str, str], tuple[int, Decimal]] = {}
        for r in rows:
            key = (r["owner"], r["symbol"], r["exchange"], r["product"])
            cur_qty, cur_avg = pos.get(key, (0, Decimal("0")))
            q = int(r["qty"])
            px = _dec(r["price"])
            signed = q if r["order_action"] == "BUY" else -q
            if cur_qty == 0 or (cur_qty > 0 and signed > 0) or (cur_qty < 0 and signed < 0):
                new_abs = abs(cur_qty) + q
                new_avg = ((abs(cur_qty) * cur_avg) + (q * px)) / Decimal(new_abs)
                pos[key] = (cur_qty + signed, new_avg)
            else:
                new_qty = cur_qty + signed
                if new_qty == 0:
                    pos[key] = (0, Decimal("0"))
                elif (cur_qty > 0 and new_qty > 0) or (cur_qty < 0 and new_qty < 0):
                    pos[key] = (new_qty, cur_avg)
                else:
                    pos[key] = (new_qty, px)
        return pos

    def _realized_pnl_total(
        self, con: sqlite3.Connection, env: str, account: str, session_date: str
    ) -> Decimal:
        rows = con.execute(
            """
            SELECT owner, symbol, exchange, product, order_action, qty, price
            FROM fills
            WHERE env = ? AND account = ? AND session_date = ?
            ORDER BY created_ns ASC, rowid ASC
            """,
            (env, account, session_date),
        ).fetchall()
        pos: dict[tuple[str, str, str, str], tuple[int, Decimal]] = {}
        realized = Decimal("0")
        for r in rows:
            key = (r["owner"], r["symbol"], r["exchange"], r["product"])
            cur_qty, cur_avg = pos.get(key, (0, Decimal("0")))
            q = int(r["qty"])
            px = _dec(r["price"])
            signed = q if r["order_action"] == "BUY" else -q
            if cur_qty == 0 or (cur_qty > 0 and signed > 0) or (cur_qty < 0 and signed < 0):
                new_abs = abs(cur_qty) + q
                new_avg = ((abs(cur_qty) * cur_avg) + (q * px)) / Decimal(new_abs)
                pos[key] = (cur_qty + signed, new_avg)
            else:
                closed = min(abs(cur_qty), q)
                direction = Decimal("1") if cur_qty > 0 else Decimal("-1")
                realized += (px - cur_avg) * Decimal(closed) * direction
                new_qty = cur_qty + signed
                if new_qty == 0:
                    pos[key] = (0, Decimal("0"))
                elif (cur_qty > 0 and new_qty > 0) or (cur_qty < 0 and new_qty < 0):
                    pos[key] = (new_qty, cur_avg)
                else:
                    pos[key] = (new_qty, px)
        return realized

    def _available_capital(
        self, con: sqlite3.Connection, env: str, account: str, session_date: str, capital: Decimal
    ) -> Decimal:
        realized = self._realized_pnl_total(con, env, account, session_date)
        pos_map = self._owner_positions_map(con, env, account, session_date)
        open_cost = sum(
            (Decimal(abs(qty)) * avg for qty, avg in pos_map.values() if qty != 0),
            Decimal("0"),
        )
        # Active entry reservations cover only UNFILLED units so filled units are never double-counted.
        res_rows = con.execute(
            """
            SELECT cr.qty, cr.unit_price, COALESCE(o.filled_qty, 0) AS filled_qty
            FROM cash_reservations cr
            LEFT JOIN orders o ON o.intent_id = cr.intent_id
            WHERE cr.env = ? AND cr.account = ? AND cr.session_date = ? AND cr.state = 'ACTIVE'
            """,
            (env, account, session_date),
        ).fetchall()
        unfilled_reserved = Decimal("0")
        for r in res_rows:
            rem = max(0, int(r["qty"]) - int(r["filled_qty"]))
            unfilled_reserved += Decimal(rem) * _dec(r["unit_price"])
        return capital + realized - open_cost - unfilled_reserved

    def reserve_intent(
        self,
        *,
        env: str,
        account: str,
        owner: str,
        session_date: str,
        bar_ts: int,
        action: str,
        leg_id: str,
        ordinal: int,
        symbol: str,
        exchange: str,
        product: str,
        order_action: str,
        pricetype: str,
        qty: int,
        limit_price: Decimal,
        trigger_price: Decimal,
        expiry: str,
        strike: Decimal,
        opt_type: str,
        reserved_amount: Decimal,
        now_ns: int,
        parent_intent_id: str | None = None,
        check_halt: bool = False,
        check_unresolved_entry: bool = False,
        check_unresolved_exit: bool = False,
        capital: Decimal | None = None,
        max_orders_per_second: int | None = None,
    ) -> str:
        """Atomically persist an intent before sending any HTTP order request."""
        for label, val in (
            ("env", env),
            ("account", account),
            ("owner", owner),
            ("session_date", session_date),
            ("action", action),
            ("leg_id", leg_id),
        ):
            if val is None or not str(val).strip():
                raise ValueError(f"Intent identity field {label!r} must be non-empty")

        intent_id = make_intent_id(
            env, account, owner, session_date, bar_ts, action, leg_id, ordinal
        )
        with self._txn() as con:
            existing = con.execute(
                "SELECT status FROM intents WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if existing is not None:
                raise DuplicateIntentError(
                    f"Duplicate intent key {intent_id} (status={existing['status']})"
                )
            if check_halt:
                self._require_not_halted(con, env, account, owner, session_date)
            if check_unresolved_entry:
                placeholders = ",".join("?" for _ in UNRESOLVED_INTENT_STATUSES)
                unresolved = con.execute(
                    f"""
                    SELECT action, status FROM intents
                    WHERE env = ? AND account = ? AND owner = ? AND session_date = ?
                      AND status IN ({placeholders})
                    LIMIT 1
                    """,
                    (env, account, owner, session_date, *UNRESOLVED_INTENT_STATUSES),
                ).fetchone()
                if unresolved is not None:
                    raise UnresolvedStateError(
                        f"prior_{unresolved['action']}_{unresolved['status']}"
                    )
            if check_unresolved_exit:
                placeholders = ",".join("?" for _ in UNRESOLVED_INTENT_STATUSES)
                unresolved_exit = con.execute(
                    f"""
                    SELECT action, status FROM intents
                    WHERE env = ? AND account = ? AND owner = ? AND session_date = ?
                      AND symbol = ? AND exchange = ? AND product = ?
                      AND (
                          (action = 'EXIT' AND status IN ({placeholders}))
                          OR (action IN ('ENTRY', 'STOP') AND status IN ('RESERVED', 'UNKNOWN', 'STOP_PENDING'))
                      )
                    LIMIT 1
                    """,
                    (
                        env,
                        account,
                        owner,
                        session_date,
                        symbol,
                        exchange,
                        product,
                        *UNRESOLVED_INTENT_STATUSES,
                    ),
                ).fetchone()
                if unresolved_exit is not None:
                    raise UnresolvedStateError(
                        f"unresolved_{unresolved_exit['action']}_{unresolved_exit['status']}"
                    )
            if capital is not None and reserved_amount > Decimal("0"):
                free = self._available_capital(con, env, account, session_date, capital)
                if reserved_amount > free:
                    raise InsufficientCapitalError(
                        f"Need {reserved_amount}, available {free}"
                    )
            if max_orders_per_second is not None:
                self._consume_rate_slot(con, now_ns, max_orders_per_second)

            con.execute(
                """
                INSERT INTO intents (
                    intent_id, env, account, owner, session_date, bar_ts, action, leg_id, ordinal,
                    symbol, exchange, product, order_action, pricetype, qty, limit_price, trigger_price,
                    expiry, strike, opt_type, status, order_id, parent_intent_id, last_error,
                    created_ns, updated_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          'RESERVED', NULL, ?, NULL, ?, ?)
                """,
                (
                    intent_id,
                    env,
                    account,
                    owner,
                    session_date,
                    int(bar_ts),
                    action,
                    leg_id,
                    int(ordinal),
                    symbol,
                    exchange,
                    product,
                    order_action,
                    pricetype,
                    int(qty),
                    str(limit_price),
                    str(trigger_price),
                    expiry,
                    str(strike),
                    opt_type,
                    parent_intent_id,
                    int(now_ns),
                    int(now_ns),
                ),
            )
            if reserved_amount > Decimal("0"):
                unit_px = reserved_amount / Decimal(int(qty))
                con.execute(
                    """
                    INSERT INTO cash_reservations (
                        intent_id, env, account, owner, session_date, symbol,
                        qty, unit_price, amount, state, updated_ns
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                    """,
                    (
                        intent_id,
                        env,
                        account,
                        owner,
                        session_date,
                        symbol,
                        int(qty),
                        str(unit_px),
                        str(reserved_amount),
                        int(now_ns),
                    ),
                )
        return intent_id

    def mark_sent(
        self,
        intent_id: str,
        order_id: str,
        *,
        role: str,
        broker_status: str = "open",
        now_ns: int,
    ) -> None:
        with self._txn() as con:
            row = con.execute("SELECT * FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown intent_id={intent_id}")
            con.execute(
                "UPDATE intents SET status='SENT', order_id=?, updated_ns=? WHERE intent_id=?",
                (str(order_id), int(now_ns), intent_id),
            )
            con.execute(
                """
                INSERT INTO orders (
                    order_id, intent_id, env, account, owner, session_date, symbol, exchange,
                    product, order_action, role, pricetype, requested_qty, filled_qty,
                    avg_price, price, trigger_price, broker_status, updated_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '0', ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    broker_status = excluded.broker_status,
                    updated_ns = excluded.updated_ns
                """,
                (
                    str(order_id),
                    intent_id,
                    row["env"],
                    row["account"],
                    row["owner"],
                    row["session_date"],
                    row["symbol"],
                    row["exchange"],
                    row["product"],
                    row["order_action"],
                    role,
                    row["pricetype"],
                    int(row["qty"]),
                    row["limit_price"],
                    row["trigger_price"],
                    broker_status.lower(),
                    int(now_ns),
                ),
            )

    def mark_status(
        self,
        intent_id: str,
        status: str,
        *,
        error: str | None = None,
        release_reservation: bool = False,
        now_ns: int,
    ) -> None:
        with self._txn() as con:
            con.execute(
                "UPDATE intents SET status=?, last_error=?, updated_ns=? WHERE intent_id=?",
                (status, error, int(now_ns), intent_id),
            )
            if release_reservation:
                con.execute(
                    "UPDATE cash_reservations SET state='RELEASED', updated_ns=? WHERE intent_id=?",
                    (int(now_ns), intent_id),
                )

    def update_order_terms(
        self,
        order_id: str,
        *,
        requested_qty: int,
        price: Decimal,
        trigger_price: Decimal,
        now_ns: int,
    ) -> None:
        with self._txn() as con:
            con.execute(
                """
                UPDATE orders
                SET requested_qty=?, price=?, trigger_price=?, updated_ns=?
                WHERE order_id=?
                """,
                (int(requested_qty), str(price), str(trigger_price), int(now_ns), str(order_id)),
            )

    def update_order_broker_status(
        self,
        order_id: str,
        broker_status: str,
        *,
        filled_qty: int | None = None,
        avg_price: Decimal | None = None,
        now_ns: int,
    ) -> None:
        norm = broker_status.strip().lower()
        with self._txn() as con:
            order = con.execute("SELECT * FROM orders WHERE order_id = ?", (str(order_id),)).fetchone()
            if order is None:
                return
            new_filled = max(int(order["filled_qty"]), int(filled_qty or 0))
            new_avg = str(avg_price) if avg_price is not None and avg_price > 0 else order["avg_price"]
            con.execute(
                "UPDATE orders SET broker_status=?, filled_qty=?, avg_price=?, updated_ns=? WHERE order_id=?",
                (norm, new_filled, new_avg, int(now_ns), str(order_id)),
            )
            if norm in TERMINAL_BROKER_STATUSES:
                intent_status = {
                    "complete": "COMPLETE",
                    "cancelled": "CANCELLED",
                    "rejected": "REJECTED",
                }[norm]
                con.execute(
                    "UPDATE intents SET status=?, updated_ns=? WHERE intent_id=?",
                    (intent_status, int(now_ns), order["intent_id"]),
                )
                con.execute(
                    "UPDATE cash_reservations SET state='RELEASED', updated_ns=? WHERE intent_id=?",
                    (int(now_ns), order["intent_id"]),
                )
            else:
                # Non-terminal broker confirmation clears STOP_PENDING so a lost cancel can retry safely.
                con.execute(
                    """
                    UPDATE intents SET status='SENT', updated_ns=?
                    WHERE intent_id=? AND status='STOP_PENDING'
                    """,
                    (int(now_ns), order["intent_id"]),
                )

    def record_fill(
        self,
        *,
        order_id: str,
        fill_key: str,
        qty: int,
        price: Decimal,
        now_ns: int,
    ) -> bool:
        """Idempotently record a broker fill by (order_id, fill_key). Returns True if newly inserted."""
        with self._txn() as con:
            order = con.execute("SELECT * FROM orders WHERE order_id = ?", (str(order_id),)).fetchone()
            if order is None:
                return False
            cur = con.execute(
                """
                INSERT OR IGNORE INTO fills (
                    order_id, fill_key, intent_id, env, account, owner, session_date,
                    symbol, exchange, product, order_action, qty, price, created_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(order_id),
                    str(fill_key),
                    order["intent_id"],
                    order["env"],
                    order["account"],
                    order["owner"],
                    order["session_date"],
                    order["symbol"],
                    order["exchange"],
                    order["product"],
                    order["order_action"],
                    int(qty),
                    str(price),
                    int(now_ns),
                ),
            )
            if cur.rowcount == 0:
                return False
            total_row = con.execute(
                "SELECT SUM(qty) AS q_sum FROM fills WHERE order_id = ?", (str(order_id),)
            ).fetchone()
            filled_total = int(total_row["q_sum"] or 0)
            broker_status = order["broker_status"]
            if filled_total >= int(order["requested_qty"]):
                broker_status = "complete"
                con.execute(
                    "UPDATE intents SET status='COMPLETE', updated_ns=? WHERE intent_id=?",
                    (int(now_ns), order["intent_id"]),
                )
                con.execute(
                    "UPDATE cash_reservations SET state='RELEASED', updated_ns=? WHERE intent_id=?",
                    (int(now_ns), order["intent_id"]),
                )
            elif filled_total > 0 and broker_status not in TERMINAL_BROKER_STATUSES:
                broker_status = "partially filled"
            con.execute(
                "UPDATE orders SET filled_qty=?, broker_status=?, updated_ns=? WHERE order_id=?",
                (filled_total, broker_status, int(now_ns), str(order_id)),
            )
            return True

    def halt_owner(
        self, env: str, account: str, owner: str, session_date: str, reason: str, now_ns: int
    ) -> None:
        with self._txn() as con:
            con.execute(
                """
                INSERT INTO owner_state (env, account, owner, session_date, halted_reason, updated_ns)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(env, account, owner, session_date) DO UPDATE SET
                    halted_reason = COALESCE(owner_state.halted_reason, excluded.halted_reason),
                    updated_ns = excluded.updated_ns
                """,
                (env, account, owner, session_date, reason, int(now_ns)),
            )

    def get_halt_reasons(
        self, env: str, account: str, owner: str, session_date: str
    ) -> list[str]:
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT owner, halted_reason FROM owner_state
                WHERE env = ? AND account = ? AND session_date = ?
                  AND owner IN (?, ?) AND halted_reason IS NOT NULL
                """,
                (env, account, session_date, ACCOUNT_SENTINEL, owner),
            ).fetchall()
            return [f"{r['owner']}:{r['halted_reason']}" for r in rows]

    def owner_position(
        self,
        env: str,
        account: str,
        owner: str,
        session_date: str,
        symbol: str,
        exchange: str,
        product: str,
    ) -> int:
        with self._connect() as con:
            pos_map = self._owner_positions_map(con, env, account, session_date)
            return pos_map.get((owner, symbol, exchange, product), (0, Decimal("0")))[0]

    def all_open_positions(
        self, env: str, account: str, session_date: str
    ) -> dict[tuple[str, str, str, str], tuple[int, Decimal]]:
        with self._connect() as con:
            pos_map = self._owner_positions_map(con, env, account, session_date)
            return {k: v for k, v in pos_map.items() if v[0] != 0}

    def pnl_snapshot_detailed(
        self,
        env: str,
        account: str,
        session_date: str,
        marks: dict[str, Decimal],
        *,
        mark_timestamps: dict[str, float] | None = None,
        now_ts: float | None = None,
        max_mark_age_s: float | None = None,
    ) -> tuple[Decimal, Decimal, Decimal, list[str], list[str]]:
        """Return (realized, unrealized, total, missing_marks, stale_marks)."""
        with self._connect() as con:
            realized = self._realized_pnl_total(con, env, account, session_date)
            pos_map = self._owner_positions_map(con, env, account, session_date)
            unrealized = Decimal("0")
            missing: list[str] = []
            stale: list[str] = []
            for (_, symbol, _, _), (qty, avg) in pos_map.items():
                if qty == 0:
                    continue
                px = marks.get(symbol)
                if px is None or not isinstance(px, Decimal) or not px.is_finite() or px <= Decimal("0"):
                    if symbol not in missing:
                        missing.append(symbol)
                    continue
                if mark_timestamps is not None and now_ts is not None and max_mark_age_s is not None:
                    mts = mark_timestamps.get(symbol)
                    if mts is None or (float(now_ts) - float(mts)) > float(max_mark_age_s):
                        if symbol not in stale:
                            stale.append(symbol)
                        continue
                unrealized += (px - avg) * Decimal(qty)
            return realized, unrealized, realized + unrealized, sorted(missing), sorted(stale)

    def pnl_snapshot(
        self, env: str, account: str, session_date: str, marks: dict[str, Decimal]
    ) -> tuple[Decimal, Decimal, Decimal]:
        realized, unrealized, total, _, _ = self.pnl_snapshot_detailed(
            env, account, session_date, marks
        )
        return realized, unrealized, total

    def active_orders_for_owner(
        self,
        env: str,
        account: str,
        owner: str,
        session_date: str,
        symbol: str | None = None,
        *,
        role: str | None = None,
    ) -> list[dict]:
        clauses = [
            "env = ?",
            "account = ?",
            "owner = ?",
            "session_date = ?",
            "broker_status NOT IN ('complete', 'cancelled', 'rejected')",
        ]
        params: list[object] = [env, account, owner, session_date]
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        where = " AND ".join(clauses)
        with self._connect() as con:
            rows = con.execute(f"SELECT * FROM orders WHERE {where}", params).fetchall()
            return [dict(r) for r in rows]

    def all_orders(self, env: str, account: str, session_date: str) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM orders WHERE env=? AND account=? AND session_date=?",
                (env, account, session_date),
            ).fetchall()
            return [dict(r) for r in rows]

    def all_active_orders(self, env: str, account: str, session_date: str) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT * FROM orders
                WHERE env=? AND account=? AND session_date=?
                  AND broker_status NOT IN ('complete', 'cancelled', 'rejected')
                """,
                (env, account, session_date),
            ).fetchall()
            return [dict(r) for r in rows]

    def intent_status(self, intent_id: str) -> str | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT status FROM intents WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            return str(row["status"]) if row is not None else None

    def unresolved_intents_for_owner(
        self,
        env: str,
        account: str,
        owner: str,
        session_date: str,
        symbol: str,
        exchange: str,
        product: str,
        *,
        action: str | None = None,
    ) -> list[dict]:
        placeholders = ",".join("?" for _ in UNRESOLVED_INTENT_STATUSES)
        clauses = [
            "env = ?",
            "account = ?",
            "owner = ?",
            "session_date = ?",
            "symbol = ?",
            "exchange = ?",
            "product = ?",
            f"status IN ({placeholders})",
        ]
        params: list[object] = [
            env,
            account,
            owner,
            session_date,
            symbol,
            exchange,
            product,
            *UNRESOLVED_INTENT_STATUSES,
        ]
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        with self._connect() as con:
            rows = con.execute(
                f"SELECT * FROM intents WHERE {' AND '.join(clauses)}", params
            ).fetchall()
            return [dict(r) for r in rows]

    def active_exit_summary(
        self,
        env: str,
        account: str,
        owner: str,
        session_date: str,
        symbol: str,
        exchange: str,
        product: str,
    ) -> dict:
        with self._connect() as con:
            working = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT * FROM orders
                    WHERE env=? AND account=? AND owner=? AND session_date=?
                      AND symbol=? AND exchange=? AND product=? AND role='EXIT'
                      AND broker_status NOT IN ('complete', 'cancelled', 'rejected')
                    """,
                    (env, account, owner, session_date, symbol, exchange, product),
                ).fetchall()
            ]
            pending_qty = sum(
                max(0, int(r["requested_qty"]) - int(r["filled_qty"])) for r in working
            )
            placeholders = ",".join("?" for _ in UNRESOLVED_INTENT_STATUSES)
            unbound = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT * FROM intents
                    WHERE env=? AND account=? AND owner=? AND session_date=?
                      AND symbol=? AND exchange=? AND product=?
                      AND action='EXIT' AND status IN ({placeholders})
                    """,
                    (
                        env,
                        account,
                        owner,
                        session_date,
                        symbol,
                        exchange,
                        product,
                        *UNRESOLVED_INTENT_STATUSES,
                    ),
                ).fetchall()
            ]
            # Unbound/unknown exit intents have no confirmed order row yet.
            bound_ids = {r["intent_id"] for r in working}
            pending_intents = [u for u in unbound if u["intent_id"] not in bound_ids]
            return {
                "working_exits": working,
                "pending_exit_qty": pending_qty,
                "pending_exit_intents": pending_intents,
            }

    def unknown_intents(self, env: str, account: str, session_date: str) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT * FROM intents
                WHERE env=? AND account=? AND session_date=?
                  AND status IN ('UNKNOWN', 'RESERVED') AND order_id IS NULL
                """,
                (env, account, session_date),
            ).fetchall()
            return [dict(r) for r in rows]

    def unresolved_owners(self, env: str, account: str, session_date: str) -> list[str]:
        with self._connect() as con:
            owners: set[str] = set()
            pos_map = self._owner_positions_map(con, env, account, session_date)
            for (owner, _, _, _), (qty, _) in pos_map.items():
                if qty != 0:
                    owners.add(owner)
            placeholders = ",".join("?" for _ in UNRESOLVED_INTENT_STATUSES)
            for r in con.execute(
                f"""
                SELECT DISTINCT owner FROM intents
                WHERE env=? AND account=? AND session_date=? AND status IN ({placeholders})
                """,
                (env, account, session_date, *UNRESOLVED_INTENT_STATUSES),
            ).fetchall():
                owners.add(str(r["owner"]))
            for r in con.execute(
                """
                SELECT DISTINCT owner FROM orders
                WHERE env=? AND account=? AND session_date=?
                  AND broker_status NOT IN ('complete', 'cancelled', 'rejected')
                """,
                (env, account, session_date),
            ).fetchall():
                owners.add(str(r["owner"]))
            return sorted(owners)

    def bound_order_ids(self) -> set[str]:
        with self._connect() as con:
            rows = con.execute("SELECT order_id FROM orders").fetchall()
            return {str(r["order_id"]) for r in rows}
