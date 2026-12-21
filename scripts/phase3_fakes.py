"""Phase 3 offline comparison. No broker client, network transport or credentials."""
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import sqlite3
from threading import Lock

from prism.live.batch_runner import BatchDispatcher, StrategyBinding
from rms_fixtures import Decision, outcome


AT = datetime(2026, 3, 9, 9, 31, tzinfo=timezone(timedelta(hours=5, minutes=30)))
ORB = Decision("Orb", AT, "NIFTY", date(2026, 3, 10), "CE", 0, 50, 25024, 65, 24980)
EMA = replace(ORB, strategy="Ema")
IDS = {"Orb": 1, "Ema": 2}
PRICE = 110  # Synthetic marketable limit, whole rupees in this fixture.


@dataclass
class Run:
    identity: int
    decision: Decision
    units: int = 0
    stop_units: int = 0
    working: int = 0
    pending: bool = False


class Venue:
    """Deterministic fake. Each strategy owns a distinct run on one account."""
    expected_mode = "sandbox"

    def __init__(self, capital=50_000):
        self.capital = capital
        self.runs = {}
        self.trace = []
        self.fills = set()
        self.isolated = self.analyzer = True
        self.feed_ok = True
        self.halt = None
        self.templates = {1: ORB, 2: EMA}
        self.spot = ORB.spot
        self.replace_on_close = False
        self.lose_ack = False
        self.partial = False
        self.delay_exit = False
        self.barrier = None
        self.lock = Lock()
        self.submissions = 0

    @property
    def available(self):
        return self.capital - sum((r.units + r.working) * PRICE for r in self.runs.values())

    def require_mode(self):
        if self.isolated is not True or self.analyzer is not True:
            raise PermissionError("sandbox isolation unavailable")

    def strategy_status(self, sid):
        run = self.runs.get(sid)
        if self.barrier:
            self.barrier.wait(timeout=5)
        return {"data": {"strategy_kind": "batch", "live_enabled": False,
                         "status": "running" if run else "stopped",
                         "current_run_id": run.identity if run else None}}

    def strategy_start(self, sid, mode):
        if mode != "sandbox":
            raise PermissionError(mode)
        return self.open(sid, replace(self.templates[sid], spot=self.spot))

    def open(self, sid, decision):
        self.require_mode()
        with self.lock:
            self.submissions += 1
            if sid in self.runs:
                raise RuntimeError("already running")
            if decision.qty * PRICE > self.available:
                raise ValueError("insufficient capital")
            run = Run(self.submissions, decision, working=decision.qty)
            self.runs[sid] = run
            self.trace.append(("open", sid, run.identity, decision.contract))
            self.fill(sid, "initial", 65 if self.partial else decision.qty)
            if self.lose_ack:
                raise TimeoutError("ack lost after acceptance")
            leg = dict(underlying=decision.underlying, expiry=decision.expiry.isoformat(),
                       side=decision.side, strike=decision.contract[3], quantity=decision.qty)
            return {"status": "started", "run_id": run.identity, "legs": [leg]}

    def fill(self, sid, fill_id, units):
        run = self.runs[sid]
        key = (sid, run.identity, fill_id)
        if key in self.fills:
            return
        if not 0 < units <= run.working:
            raise ValueError("unexpected fill")
        self.fills.add(key)
        run.working -= units
        run.units += units
        # Model immediate protection only. No inference about real latency.
        run.stop_units = run.units
        self.trace.append(("protected", sid, run.identity, run.units))

    def strategy_close_all(self, sid):
        return self.close(sid, expected=None)

    def close(self, sid, expected):
        self.require_mode()
        run = self.runs[sid]
        if self.replace_on_close:
            self.runs[sid] = run = replace(run, identity=run.identity + 100)
        if expected is not None and run.identity != expected:
            return {"status": "blocked"}
        run.pending = True
        self.trace.append(("cancel_requested", sid, run.identity, run.units))
        if not self.delay_exit:
            self.confirm_flat(sid)
        return {"run_id": run.identity, "stop_pending": self.delay_exit,
                "status": "stop_pending" if self.delay_exit else "closed"}

    def confirm_flat(self, sid):
        self.require_mode()
        run = self.runs[sid]
        if not run.pending:
            raise ValueError("no pending close")
        run.working = run.stop_units = 0
        self.trace.append(("sell", sid, run.identity, run.units))
        run.units = 0
        del self.runs[sid]


class DirectModel:
    """Proposed local intent and order controls. No OpenAlgo API implementation."""
    def __init__(self, venue, path):
        self.venue = venue
        self.path = path
        self.times = deque()
        self.lock = Lock()
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS intents (owner TEXT NOT NULL, "
                       "bar INTEGER NOT NULL, state TEXT NOT NULL, PRIMARY KEY(owner,bar))")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def guard(self, decision, now_ms, *, product="MIS", kind="LIMIT", price=PRICE):
        self.venue.require_mode()
        if (product != "MIS" or kind != "LIMIT" or type(price) is not int or price <= 0
                or type(decision.qty) is not int or decision.qty <= 0 or decision.qty % 65):
            raise ValueError("invalid fixture order")
        with self.lock:
            while self.times and self.times[0] <= now_ms - 1000:
                self.times.popleft()
            if len(self.times) >= 10:
                raise ValueError("rate limit")
            self.times.append(now_ms)

    def enter(self, d):
        sid = IDS[d.strategy]
        # Fixed environment, account, action and single logical leg in this probe.
        key = (d.strategy, int(d.at.timestamp()))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM intents WHERE owner=? AND (bar=? OR state='unknown')",
                          key).fetchone():
                return {"status": "blocked"}
            self.guard(d, key[1] * 1000)
            db.execute("INSERT INTO intents VALUES (?, ?, 'unknown')", key)
        reply = self.venue.open(sid, d)
        with self.connect() as db:
            db.execute("UPDATE intents SET state='accepted' WHERE owner=? AND bar=?", key)
        return reply

    def exit(self, d, expected):
        self.guard(d, int(d.at.timestamp()) * 1000)
        # Model exclusive ownership. Real direct orders cannot use this atomic fake.
        return self.venue.close(IDS[d.strategy], expected)


class Comparison:
    def __init__(self, route, venue, folder):
        self.venue = venue
        self.route = route
        if route == "batch":
            self.adapter = BatchDispatcher.from_bindings(
                venue, [StrategyBinding(d.strategy, sid, d.underlying, d.side, d.offset,
                                        str(d.expiry), d.qty) for sid, d in venue.templates.items()],
                state_path=folder / "batch.json")
        elif route == "direct":
            self.adapter = DirectModel(venue, folder / "direct.sqlite")
        else:
            raise ValueError(route)

    def enter(self, d):
        if not self.venue.feed_ok or self.venue.halt:
            return {"status": "blocked"}
        if self.route == "batch":
            return self.adapter.enter_strategy(d.strategy, bar_close_ts=int(d.at.timestamp()))
        return self.adapter.enter(d)

    def exit(self, d, expected):
        if expected is None:
            return {"status": "blocked"}
        if self.route == "batch":
            return self.adapter.exit_strategy(d.strategy, expected_run_id=expected)
        return self.adapter.exit(d, expected)

    def spot_update(self, d, expected, spot):
        run = self.venue.runs[IDS[d.strategy]]
        state = outcome(d, spot, stop_state="PROTECTED" if run.stop_units == run.units else "UNKNOWN",
                        remaining=run.units, working=bool(run.stop_units), matched=1)
        if state == "WAIT_FOR_RMS" and not run.pending:
            return self.exit(d, expected)
        return {"status": state}
