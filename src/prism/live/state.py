"""Durable SQLite session journal and OS FileLock owner guard (Task 5).

Never stores credentials, tokens, or API keys. Commits unique intents BEFORE any
RMS network call and fails closed on corruption, crashes, lost replies, or
unresolved cross-day exposure.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
from typing import Any

from prism.lock import FileLock

VALID_STATES = frozenset({"READY", "INTENT", "ACTIVE", "EXIT_PENDING", "FLAT", "UNKNOWN"})
UNRESOLVED_STATES = frozenset({"INTENT", "ACTIVE", "EXIT_PENDING", "UNKNOWN"})
_VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "READY": frozenset({"INTENT", "UNKNOWN"}),
    "INTENT": frozenset({"ACTIVE", "UNKNOWN"}),
    "ACTIVE": frozenset({"EXIT_PENDING", "FLAT", "UNKNOWN"}),
    "EXIT_PENDING": frozenset({"FLAT", "UNKNOWN"}),
    "UNKNOWN": frozenset({"ACTIVE", "EXIT_PENDING", "FLAT", "UNKNOWN"}),
    "FLAT": frozenset(),
}


class StateError(RuntimeError):
    """Base error for session state store failures."""


class DuplicateIntentError(StateError):
    """Raised when an intent key has already been recorded."""


class StateTransitionError(StateError):
    """Raised on illegal state machine transitions or unsafe day rollover resets."""


class StateCorruptionError(StateError):
    """Raised when the local SQLite journal fails integrity checks or cannot be read."""


@dataclass(frozen=True)
class IntentKey:
    account_alias: str
    mode: str
    session_date: str
    strategy_pair: str
    signal_bar_ts: int

    def __post_init__(self) -> None:
        if str(self.mode).strip().lower() != "sandbox":
            raise ValueError(f"Only sandbox mode is permitted in state journal, got {self.mode!r}")
        if not self.account_alias or not self.session_date or not self.strategy_pair:
            raise ValueError("IntentKey fields must be non-empty")
        object.__setattr__(self, "mode", "sandbox")
        object.__setattr__(self, "signal_bar_ts", int(self.signal_bar_ts))

    def as_tuple(self) -> tuple[str, str, str, str, int]:
        return (
            self.account_alias,
            self.mode,
            self.session_date,
            self.strategy_pair,
            self.signal_bar_ts,
        )


def _now_ts() -> int:
    return int(time.time())


class SessionStateStore:
    """Single-runner SQLite WAL state journal guarded by a session-wide FileLock."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        lock_path: Path | str | None = None,
        lock_timeout: float = 1.0,
    ) -> None:
        self.db_path = Path(db_path)
        self.lock_path = Path(lock_path) if lock_path is not None else self.db_path.with_name("runner.lock")
        self._lock = FileLock(self.lock_path, timeout=lock_timeout)
        self._conn: sqlite3.Connection | None = None

    def acquire(self) -> "SessionStateStore":
        if self._conn is not None:
            return self
        self._lock.acquire()
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level="IMMEDIATE")
            conn.row_factory = sqlite3.Row
            try:
                check = conn.execute("PRAGMA quick_check").fetchone()
                if not check or str(check[0]).lower() != "ok":
                    raise StateCorruptionError(f"SQLite quick_check failed on {self.db_path}: {check}")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS intents (
                        account_alias TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        session_date TEXT NOT NULL,
                        strategy_pair TEXT NOT NULL,
                        signal_bar_ts INTEGER NOT NULL,
                        direction INTEGER NOT NULL,
                        decision_id TEXT NOT NULL,
                        expected_contract TEXT NOT NULL,
                        rms_strategy_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        rms_run_id INTEGER,
                        net_pnl_paise INTEGER NOT NULL DEFAULT 0,
                        halt_reason TEXT NOT NULL DEFAULT '',
                        updated_at_ts INTEGER NOT NULL,
                        PRIMARY KEY (account_alias, mode, session_date, strategy_pair, signal_bar_ts)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_halts (
                        session_date TEXT PRIMARY KEY,
                        halted INTEGER NOT NULL DEFAULT 0,
                        halt_reason TEXT NOT NULL DEFAULT '',
                        updated_at_ts INTEGER NOT NULL
                    )
                    """
                )
                conn.commit()
            except sqlite3.DatabaseError as exc:
                conn.close()
                raise StateCorruptionError(f"Corrupt or unreadable state DB {self.db_path}: {type(exc).__name__}") from exc
            self._conn = conn
            return self
        except BaseException:
            self._lock.release()
            raise

    def close(self) -> None:
        conn = self._conn
        self._conn = None
        try:
            if conn is not None:
                conn.close()
        finally:
            self._lock.release()

    def __enter__(self) -> "SessionStateStore":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StateError("SessionStateStore is not acquired")
        return self._conn

    def record_intent(
        self,
        key: IntentKey,
        *,
        direction: int,
        decision_id: str,
        expected_contract: str,
        rms_strategy_id: int,
    ) -> None:
        """Persist unique INTENT before calling RMS; rejects duplicate keys."""
        if direction not in (1, -1):
            raise ValueError(f"direction must be +1 or -1, got {direction!r}")
        conn = self._require_conn()
        try:
            conn.execute(
                """
                INSERT INTO intents (
                    account_alias, mode, session_date, strategy_pair, signal_bar_ts,
                    direction, decision_id, expected_contract, rms_strategy_id,
                    status, rms_run_id, net_pnl_paise, halt_reason, updated_at_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'INTENT', NULL, 0, '', ?)
                """,
                (
                    *key.as_tuple(),
                    int(direction),
                    str(decision_id),
                    str(expected_contract),
                    int(rms_strategy_id),
                    _now_ts(),
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise DuplicateIntentError(f"Intent already recorded for key={key.as_tuple()}") from exc

    def get_intent(self, key: IntentKey) -> dict[str, Any] | None:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT * FROM intents
            WHERE account_alias=? AND mode=? AND session_date=? AND strategy_pair=? AND signal_bar_ts=?
            """,
            key.as_tuple(),
        ).fetchone()
        return dict(row) if row is not None else None

    def transition(
        self,
        key: IntentKey,
        new_status: str,
        *,
        rms_run_id: int | None = None,
        net_pnl_paise: int | None = None,
        halt_reason: str | None = None,
    ) -> None:
        if new_status not in VALID_STATES:
            raise ValueError(f"Invalid status: {new_status!r}")
        conn = self._require_conn()
        row = self.get_intent(key)
        if row is None:
            raise StateTransitionError(f"Intent not found for key={key.as_tuple()}")
        cur_status = str(row["status"])
        if new_status not in _VALID_TRANSITIONS[cur_status]:
            raise StateTransitionError(f"Illegal transition {cur_status} -> {new_status}")
        next_run_id = row["rms_run_id"] if rms_run_id is None else int(rms_run_id)
        next_pnl = row["net_pnl_paise"] if net_pnl_paise is None else int(net_pnl_paise)
        next_reason = row["halt_reason"] if halt_reason is None else str(halt_reason)
        conn.execute(
            """
            UPDATE intents
            SET status=?, rms_run_id=?, net_pnl_paise=?, halt_reason=?, updated_at_ts=?
            WHERE account_alias=? AND mode=? AND session_date=? AND strategy_pair=? AND signal_bar_ts=?
            """,
            (new_status, next_run_id, next_pnl, next_reason, _now_ts(), *key.as_tuple()),
        )
        conn.commit()

    def mark_rejected_flat(self, key: IntentKey, *, reason: str) -> None:
        """Record an explicitly rejected zero-fill RMS start as FLAT without entering ACTIVE."""
        conn = self._require_conn()
        row = self.get_intent(key)
        if row is None or str(row["status"]) not in ("INTENT", "UNKNOWN"):
            raise StateTransitionError(f"Cannot mark rejected for status={row['status'] if row else None}")
        conn.execute(
            """
            UPDATE intents
            SET status='FLAT', halt_reason=?, updated_at_ts=?
            WHERE account_alias=? AND mode=? AND session_date=? AND strategy_pair=? AND signal_bar_ts=?
            """,
            (str(reason), _now_ts(), *key.as_tuple()),
        )
        conn.commit()

    def mark_unknown(self, key: IntentKey, *, reason: str) -> None:
        """Transition intent to UNKNOWN and halt BOTH sides for the session."""
        conn = self._require_conn()
        row = self.get_intent(key)
        if row is None:
            raise StateTransitionError(f"Intent not found for key={key.as_tuple()}")
        conn.execute(
            """
            UPDATE intents
            SET status='UNKNOWN', halt_reason=?, updated_at_ts=?
            WHERE account_alias=? AND mode=? AND session_date=? AND strategy_pair=? AND signal_bar_ts=?
            """,
            (str(reason), _now_ts(), *key.as_tuple()),
        )
        conn.execute(
            """
            INSERT INTO session_halts (session_date, halted, halt_reason, updated_at_ts)
            VALUES (?, 1, ?, ?)
            ON CONFLICT(session_date) DO UPDATE SET
                halted=1,
                halt_reason=CASE WHEN halt_reason='' THEN excluded.halt_reason ELSE halt_reason || ';' || excluded.halt_reason END,
                updated_at_ts=excluded.updated_at_ts
            """,
            (key.session_date, str(reason), _now_ts()),
        )
        conn.commit()

    def set_halt(self, session_date: str, reason: str) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO session_halts (session_date, halted, halt_reason, updated_at_ts)
            VALUES (?, 1, ?, ?)
            ON CONFLICT(session_date) DO UPDATE SET
                halted=1,
                halt_reason=CASE WHEN halt_reason='' THEN excluded.halt_reason ELSE halt_reason || ';' || excluded.halt_reason END,
                updated_at_ts=excluded.updated_at_ts
            """,
            (str(session_date), str(reason), _now_ts()),
        )
        conn.commit()

    def unresolved_intents(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM intents WHERE status IN ('INTENT', 'ACTIVE', 'EXIT_PENDING', 'UNKNOWN') ORDER BY session_date, signal_bar_ts"
        ).fetchall()
        return [dict(r) for r in rows]

    def recover_on_startup(self, session_date: str) -> dict[str, Any]:
        """Convert interrupted INTENT rows into UNKNOWN+halt and return full recovery snapshot."""
        conn = self._require_conn()
        interrupted = conn.execute("SELECT * FROM intents WHERE status = 'INTENT'").fetchall()
        for row in interrupted:
            ikey = IntentKey(
                account_alias=row["account_alias"],
                mode=row["mode"],
                session_date=row["session_date"],
                strategy_pair=row["strategy_pair"],
                signal_bar_ts=row["signal_bar_ts"],
            )
            self.mark_unknown(ikey, reason="interrupted_intent")

        unresolved = self.unresolved_intents()
        unknown_intents = [r for r in unresolved if r["status"] == "UNKNOWN"]
        active_intents = [r for r in unresolved if r["status"] in ("ACTIVE", "EXIT_PENDING")]
        summary = self.get_session_summary(session_date)
        return {
            "unknown_intents": unknown_intents,
            "active_intents": active_intents,
            "unresolved_exposure": unresolved,
            "halted": summary["halted"] or bool(unknown_intents),
            "halt_reason": summary["halt_reason"],
        }

    def get_session_summary(self, session_date: str) -> dict[str, Any]:
        conn = self._require_conn()
        agg = conn.execute(
            """
            SELECT COUNT(*) AS starts, COALESCE(SUM(net_pnl_paise), 0) AS net_pnl_paise
            FROM intents WHERE session_date = ?
            """,
            (str(session_date),),
        ).fetchone()
        halt_row = conn.execute(
            "SELECT halted, halt_reason FROM session_halts WHERE session_date = ?",
            (str(session_date),),
        ).fetchone()
        unresolved = self.unresolved_intents()
        return {
            "session_date": str(session_date),
            "starts": int(agg["starts"]),
            "net_pnl_paise": int(agg["net_pnl_paise"]),
            "halted": bool(halt_row["halted"]) if halt_row else False,
            "halt_reason": str(halt_row["halt_reason"]) if halt_row else "",
            "unresolved_count": len(unresolved),
        }

    def can_dispatch_new_intent(self, session_date: str) -> bool:
        summ = self.get_session_summary(session_date)
        return not summ["halted"] and summ["unresolved_count"] == 0

    def clear_day_if_reconciled(self, session_date: str) -> None:
        """Allow starting a fresh session date only when zero prior unresolved exposure exists."""
        unresolved = self.unresolved_intents()
        if unresolved:
            raise StateTransitionError(
                f"Cannot clear day {session_date}: {len(unresolved)} unresolved intent(s) remain"
            )
        conn = self._require_conn()
        conn.execute("DELETE FROM session_halts WHERE session_date = ? AND halted = 0", (str(session_date),))
        conn.commit()


__all__ = [
    "DuplicateIntentError",
    "IntentKey",
    "SessionStateStore",
    "StateCorruptionError",
    "StateError",
    "StateTransitionError",
    "UNRESOLVED_STATES",
    "VALID_STATES",
]
