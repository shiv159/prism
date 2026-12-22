"""Tests for SQLite session state journal, FileLock exclusivity, crash recovery, and rollover."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from prism.live.state import (
    DuplicateIntentError,
    IntentKey,
    SessionStateStore,
    StateCorruptionError,
    StateTransitionError,
)


def _key(bar_ts: int = 1773028800, session_date: str = "2026-03-09") -> IntentKey:
    return IntentKey(
        account_alias="sandbox_acct",
        mode="sandbox",
        session_date=session_date,
        strategy_pair="10:11",
        signal_bar_ts=bar_ts,
    )


def test_runner_state_two_processes_blocked_by_file_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    lock_path = tmp_path / "runner.lock"
    with SessionStateStore(db_path, lock_path=lock_path, lock_timeout=0.5):
        # A second process attempting to open the same session lock MUST fail cleanly.
        script = (
            "from pathlib import Path; "
            "from prism.live.state import SessionStateStore; "
            f"SessionStateStore(Path(r'{db_path}'), lock_path=Path(r'{lock_path}'), lock_timeout=0.15).acquire()"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
        )
        assert proc.returncode != 0
        assert "TimeoutError" in proc.stderr


def test_runner_state_lifecycle_and_duplicate_prevention(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    lock_path = tmp_path / "runner.lock"
    with SessionStateStore(db_path, lock_path=lock_path) as store:
        k = _key()
        assert store.can_dispatch_new_intent("2026-03-09") is True
        store.record_intent(
            k,
            direction=1,
            decision_id="dec_001",
            expected_contract="NIFTY10MAR2625000CE",
            rms_strategy_id=10,
        )
        # Duplicate intent for same key is rejected.
        with pytest.raises(DuplicateIntentError):
            store.record_intent(
                k,
                direction=1,
                decision_id="dec_001_dup",
                expected_contract="NIFTY10MAR2625000CE",
                rms_strategy_id=10,
            )
        # Invalid transition INTENT -> FLAT directly is forbidden.
        with pytest.raises(StateTransitionError):
            store.transition(k, "FLAT")

        store.transition(k, "ACTIVE", rms_run_id=9001)
        assert store.get_intent(k)["status"] == "ACTIVE"
        assert store.get_intent(k)["rms_run_id"] == 9001
        assert store.get_session_summary("2026-03-09")["starts"] == 1
        # While ACTIVE, new intents on EITHER side are blocked.
        assert store.can_dispatch_new_intent("2026-03-09") is False

        store.transition(k, "EXIT_PENDING")
        store.transition(k, "FLAT", net_pnl_paise=-12500)
        assert store.get_intent(k)["status"] == "FLAT"
        assert store.get_session_summary("2026-03-09")["net_pnl_paise"] == -12500
        assert store.can_dispatch_new_intent("2026-03-09") is True


def test_runner_state_lost_ack_and_crash_recovery_block_both_sides(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    lock_path = tmp_path / "runner.lock"
    k = _key(1773028800)

    # Simulate crash immediately after committing INTENT (before RMS reply).
    with SessionStateStore(db_path, lock_path=lock_path) as store:
        store.record_intent(
            k,
            direction=1,
            decision_id="dec_crash",
            expected_contract="NIFTY10MAR2625000CE",
            rms_strategy_id=10,
        )

    # Restart recovers INTENT -> UNKNOWN, halts both sides, never clears!
    with SessionStateStore(db_path, lock_path=lock_path) as store2:
        recovered = store2.recover_on_startup("2026-03-09")
        assert len(recovered["unknown_intents"]) == 1
        assert store2.get_intent(k)["status"] == "UNKNOWN"
        assert store2.get_session_summary("2026-03-09")["halted"] is True
        assert store2.can_dispatch_new_intent("2026-03-09") is False
        # Later candle (even opposite direction PE) is strictly blocked!
        k_next = _key(1773028860)
        assert store2.can_dispatch_new_intent("2026-03-09") is False
        # Lost ack count stays at 1 (unresolved intent counted as a start!).
        assert store2.get_session_summary("2026-03-09")["starts"] == 1
        assert store2.get_intent(k_next) is None

    # Explicit unknown via timeout/malformed reply also persists halt across restart.
    db_path2 = tmp_path / "state2.sqlite"
    lock_path2 = tmp_path / "runner2.lock"
    with SessionStateStore(db_path2, lock_path=lock_path2) as s:
        s.record_intent(k, direction=-1, decision_id="dec_to", expected_contract="NIFTY10MAR2625000PE", rms_strategy_id=11)
        s.mark_unknown(k, reason="rms_timeout")
    with SessionStateStore(db_path2, lock_path=lock_path2) as s2:
        summ = s2.get_session_summary("2026-03-09")
        assert summ["halted"] is True
        assert "rms_timeout" in summ["halt_reason"]
        assert s2.can_dispatch_new_intent("2026-03-09") is False


def test_runner_state_corrupt_storage_and_halt_restart(tmp_path: Path) -> None:
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_bytes(b"NOT A VALID SQLITE FILE")
    with pytest.raises(StateCorruptionError):
        SessionStateStore(corrupt_db, lock_path=tmp_path / "c.lock").acquire()

    # Restart after explicit halt preserves halt reason.
    good_db = tmp_path / "halt.sqlite"
    with SessionStateStore(good_db, lock_path=tmp_path / "h.lock") as s:
        s.set_halt("2026-03-09", "feed_gap_detected")
    with SessionStateStore(good_db, lock_path=tmp_path / "h.lock") as s2:
        summ = s2.get_session_summary("2026-03-09")
        assert summ["halted"] is True
        assert summ["halt_reason"] == "feed_gap_detected"
        assert s2.can_dispatch_new_intent("2026-03-09") is False


def test_runner_state_date_rollover_keeps_unresolved_exposure(tmp_path: Path) -> None:
    db_path = tmp_path / "rollover.sqlite"
    k_day1 = _key(1773028800, session_date="2026-03-09")
    with SessionStateStore(db_path, lock_path=tmp_path / "r.lock") as s:
        s.record_intent(
            k_day1,
            direction=1,
            decision_id="dec_d1",
            expected_contract="NIFTY10MAR2625000CE",
            rms_strategy_id=10,
        )
        s.transition(k_day1, "ACTIVE", rms_run_id=77)
        # Next IST day CANNOT clear daily counters while day 1 exposure is unresolved!
        rec = s.recover_on_startup("2026-03-10")
        assert len(rec["unresolved_exposure"]) == 1
        assert s.can_dispatch_new_intent("2026-03-10") is False
        assert s.get_session_summary("2026-03-09")["starts"] == 1
        assert s.get_session_summary("2026-03-10")["unresolved_count"] == 1

        # Once prior exposure is explicitly reconciled to FLAT, new day starts clean (0 starts, 0 pnl).
        s.transition(k_day1, "EXIT_PENDING")
        s.transition(k_day1, "FLAT", net_pnl_paise=-50000)
        s.clear_day_if_reconciled("2026-03-10")
        d2 = s.get_session_summary("2026-03-10")
        assert d2["starts"] == 0
        assert d2["net_pnl_paise"] == 0
        assert d2["unresolved_count"] == 0
        assert s.can_dispatch_new_intent("2026-03-10") is True

        # Ensure schema never stores credentials.
        con = sqlite3.connect(str(db_path))
        cols = [r[1].lower() for r in con.execute("PRAGMA table_info(intents)").fetchall()]
        con.close()
        assert all(bad not in c for c in cols for bad in ("token", "apikey", "secret", "password"))
