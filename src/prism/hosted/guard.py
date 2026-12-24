"""Host-local deduplication only. RMS owns all economic state."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class HostedGuard:
    def __init__(self, path, clock, authority):
        self.path = Path(path).resolve()
        self.clock = clock
        self.authority = authority

    @contextmanager
    def locked(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN EXCLUSIVE")
            db.execute("""CREATE TABLE IF NOT EXISTS intents (
                pair TEXT, day TEXT, minute INTEGER, decision TEXT, strategy INTEGER,
                expected TEXT, run INTEGER, PRIMARY KEY(pair,day,minute),
                UNIQUE(pair,decision))""")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def pair(binding):
        return json.dumps(
            [binding["account_alias"], *sorted(binding["rms_ids"].values())]
        )

    def reserve(self, db, binding, day, decision, strategy):
        db.execute(
            "INSERT INTO intents VALUES(?,?,?,?,?,?,NULL)",
            (
                self.pair(binding),
                day,
                int(decision["ts"] // 60),
                decision["decision_id"],
                strategy,
                json.dumps(decision["contract"], sort_keys=True, allow_nan=False),
            ),
        )

    def reconcile(self, db, binding, runs):
        pair = self.pair(binding)
        for day, decision, strategy, expected, run in db.execute(
            "SELECT day,decision,strategy,expected,run FROM intents WHERE pair=?",
            (pair,),
        ):
            actual = runs.get(decision)
            if (
                not actual
                or actual["session_date"] != day
                or actual["rms_strategy_id"] != strategy
                or actual["expected_contract"] != json.loads(expected)
                or run is not None
                and actual["rms_run_id"] != run
            ):
                return False
            if run is None:
                self.bind(db, binding, decision, actual["rms_run_id"])
        return True

    def bind(self, db, binding, decision, run):
        updated = db.execute(
            "UPDATE intents SET run=? WHERE pair=? AND decision=? AND (run IS NULL OR run=?)",
            (run, self.pair(binding), decision, run),
        )
        if updated.rowcount != 1:
            raise ValueError("Unresolved ownership")
