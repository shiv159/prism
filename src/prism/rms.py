"""Shared sandbox pair contract and start interlocks."""

from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
import math
from math import isfinite
from pathlib import Path
import re
import sqlite3
from time import time as now

IST = timezone(timedelta(hours=5, minutes=30))
SIDES = ("CE", "PE")

DEFAULTS = dict(
    strike="ATM",
    lots=1,
    stop_loss_pct=20,
    target_pct=40,
    overall_stop_loss=2400,
    max_daily_loss=5000,
    max_trades_per_day=2,
    entry_until="15:00",
    exit_at="15:05",
    trail_x=0,
    trail_y=0,
    lock_profit=None,
    fee_reserve=100,
    slippage_reserve=0,
)


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def settings(raw):
    if extra := raw.keys() - DEFAULTS.keys():
        raise ValueError(f"Unsupported RMS fields: {sorted(extra)}")
    rms = DEFAULTS | raw
    if not re.fullmatch(r"ATM|[IO]TM(?:[1-9]|[1-4][0-9]|50)", str(rms["strike"])):
        raise ValueError("Expected ATM, ITM1..50 or OTM1..50")
    for key in ("lots", "max_trades_per_day"):
        if type(rms[key]) is not int or rms[key] <= 0:
            raise ValueError(f"Expected positive integer {key}")
    if rms["lots"] > 50:
        raise ValueError("OpenAlgo Strategy RMS supports at most 50 lots")
    for key in ("stop_loss_pct", "target_pct", "overall_stop_loss", "max_daily_loss"):
        if not positive(rms[key]):
            raise ValueError(f"Expected positive {key}")
    for key in ("trail_x", "trail_y", "fee_reserve", "slippage_reserve"):
        if not nonnegative(rms[key]):
            raise ValueError(f"Invalid {key}")
    if rms["trail_y"] and not rms["trail_x"]:
        raise ValueError("trail_y requires trail_x")
    if (
        rms["stop_loss_pct"] >= 100
        or rms["target_pct"] > 100
        or rms["trail_x"] > 100
        or rms["trail_y"] > 100
        or (rms["overall_stop_loss"] + rms["fee_reserve"] + rms["slippage_reserve"])
        > rms["max_daily_loss"]
    ):
        raise ValueError("Invalid stop loss, target, trailing or daily limit")
    lock = rms["lock_profit"]
    if lock is not None:
        if not isinstance(lock, dict) or lock.get("mode") not in (
            "lock",
            "lock_and_trail",
        ):
            raise ValueError("Invalid lock_profit mode")
        keys = {"if_profit_reaches", "lock_profit"}
        if lock["mode"] == "lock_and_trail":
            keys.add("trail_step")
        positive_keys = keys - {"lock_profit"}
        if (
            lock.keys() != keys | {"mode"}
            or not all(positive(lock[k]) for k in positive_keys)
            or not nonnegative(lock["lock_profit"])
            or lock["lock_profit"] >= lock["if_profit_reaches"]
        ):
            raise ValueError("Invalid profit lock thresholds")
    times = [rms["entry_until"], rms["exit_at"]]
    if not all(re.fullmatch(r"\d\d:[0-5]\d", str(t)) for t in times) or not (
        "09:15" < times[0] < times[1] <= "15:29"
    ):
        raise ValueError("Expected 09:15 < entry_until < exit_at <= 15:29 IST")
    return rms


def from_definition(rule):
    if (
        rule.underlying != "NIFTY"
        or rule.product != "MIS"
        or rule.strike_offset != 0
        or rule.expiry_policy != "nearest_verified"
    ):
        raise ValueError("Expected NIFTY MIS ATM premium strategy")
    return settings(
        dict(
            lots=rule.lots,
            stop_loss_pct=float(rule.option_sl_pct * 100),
            target_pct=float(rule.option_target_pct * 100),
            overall_stop_loss=float(rule.overall_sl_mtm),
            max_daily_loss=float(rule.max_daily_loss),
            max_trades_per_day=rule.max_trades_per_day,
            entry_until=rule.entry_until,
            exit_at=rule.exit_at,
            fee_reserve=float(rule.fee_reserve),
            slippage_reserve=float(rule.slippage_reserve),
        )
    )


def history(client, sid, day):
    reply = client.strategyruns(strategy_id=sid, limit=100)
    if reply["status"] != "success" or not isinstance(reply["data"], list):
        raise RuntimeError("Incomplete RMS history")
    rows = reply["data"]
    if len(rows) >= 100:
        times = [datetime.fromisoformat(row["started_at"]) for row in rows]
        if (
            any(t.tzinfo is None for t in times)
            or times != sorted(times, reverse=True)
            or times[-1].astimezone(IST).date() >= day
        ):
            raise RuntimeError("Incomplete RMS history")
    return rows


@contextmanager
def ownership(ids, day, owner, *, rms_names=None):
    """Reserve each leg for the session and lock the pair until process exit."""
    ce, pe = ids
    if any(type(i) is not int or i <= 0 for i in ids) or ce == pe:
        raise ValueError("Expected two distinct RMS strategies")
    folder = Path.home() / ".prism"
    folder.mkdir(exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(folder / "pairs.sqlite3")) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS owners (
            day TEXT, sid INTEGER, ce INTEGER, pe INTEGER, owner TEXT,
            PRIMARY KEY(day, sid))""")
        with ExitStack() as locks:
            # Keep the old pair lock during upgrades and lock each leg across dates.
            names = [f"pair-{ce}-{pe}", *(f"leg-{sid}" for sid in sorted(ids))]
            for name in names:
                lock = locks.enter_context(closing(
                    sqlite3.connect(folder / f"{name}.sqlite3", timeout=0)
                ))
                try:
                    lock.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    raise RuntimeError("Concurrent RMS runner") from exc
            db.execute("""CREATE TABLE IF NOT EXISTS dispatches (
                day TEXT NOT NULL, candle INTEGER NOT NULL,
                ce INTEGER NOT NULL, pe INTEGER NOT NULL, sid INTEGER NOT NULL,
                owner TEXT NOT NULL, run_id INTEGER,
                PRIMARY KEY(ce, pe, candle))""")
            if db.execute(
                "SELECT 1 FROM dispatches WHERE run_id IS NULL "
                "AND (ce IN (?, ?) OR pe IN (?, ?)) LIMIT 1", (*ids, *ids),
            ).fetchone():
                raise RuntimeError("Unconfirmed sandbox dispatch. Inspect OpenAlgo before restarting")
            if _has_table(db, "yaml_starts") and db.execute(
                """SELECT 1 FROM yaml_starts AS s
                WHERE s.run_id IS NULL AND (s.ce IN (?, ?) OR EXISTS (
                    SELECT 1 FROM owners o WHERE o.day=s.day AND o.ce=s.ce
                    AND o.sid IN (?, ?))) LIMIT 1""", (*ids, *ids),
            ).fetchone():
                raise RuntimeError("Unconfirmed YAML start. Inspect OpenAlgo before restarting")
            # Legacy plugin rows carry no leg IDs. Treat any pending row as unsafe.
            legacy = folder / "plugin-host.sqlite3"
            if legacy.is_file():
                with closing(sqlite3.connect(legacy.as_uri() + "?mode=ro", uri=True)) as checkpoints:
                    if _has_table(checkpoints, "checkpoint"):
                        if _has_table(checkpoints, "checkpoint_pairs"):
                            pending = checkpoints.execute(
                                """SELECT 1 FROM checkpoint c LEFT JOIN checkpoint_pairs p
                                ON p.name=c.name AND p.day=c.day WHERE c.pending=1
                                AND (p.ce IS NULL OR p.ce IN (?, ?) OR p.pe IN (?, ?)) LIMIT 1""",
                                (*ids, *ids),
                            ).fetchone()
                        else:
                            pending = checkpoints.execute(
                                "SELECT 1 FROM checkpoint WHERE pending=1 LIMIT 1"
                            ).fetchone()
                        if pending:
                            raise RuntimeError("Unconfirmed plugin start. Inspect OpenAlgo before restarting")
            db.execute("""CREATE TABLE IF NOT EXISTS pair_bindings (
                ce_name TEXT PRIMARY KEY, pe_name TEXT NOT NULL,
                ce INTEGER NOT NULL, pe INTEGER NOT NULL)""")
            new_legs = []
            with db:
                if rms_names is not None:
                    db.execute("INSERT OR IGNORE INTO pair_bindings VALUES (?, ?, ?, ?)",
                               (*rms_names, *ids))
                    binding = db.execute("SELECT pe_name, ce, pe FROM pair_bindings WHERE ce_name=?",
                                         (rms_names[0],)).fetchone()
                    if binding != (rms_names[1], ce, pe):
                        raise RuntimeError("RMS pair identity changed. Reconcile the saved binding")
                for sid in ids:
                    key = (str(day), sid)
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO owners VALUES (?, ?, ?, ?, ?)",
                        (*key, ce, pe, owner),
                    )
                    if inserted.rowcount:
                        new_legs.append(sid)
                    row = db.execute(
                        "SELECT ce, pe, owner FROM owners WHERE day=? AND sid=?", key
                    ).fetchone()
                    if row != (ce, pe, owner):
                        raise RuntimeError("RMS pair already assigned")
            try:
                yield db
            except BaseException:
                # A request can only be sent after its journal row is committed.
                # Keep ownership on any attempt with a possible dispatch.
                if new_legs and not db.execute(
                    "SELECT 1 FROM dispatches WHERE day=? AND ce=? AND pe=? LIMIT 1",
                    (str(day), ce, pe),
                ).fetchone():
                    with db:
                        db.executemany("DELETE FROM owners WHERE day=? AND sid=? AND owner=?",
                                       [(str(day), sid, owner) for sid in new_legs])
                raise


def find_pair(client, names):
    reply = client.strategylist()
    if reply.get("status") != "success" or not isinstance(reply.get("data"), list):
        raise ValueError("RMS strategy list unavailable")
    ids = []
    for name in names:
        matches = [row.get("id") for row in reply["data"] if row.get("name") == name]
        if len(matches) != 1 or type(matches[0]) is not int or matches[0] <= 0:
            raise ValueError(f"Expected exactly one dedicated sandbox strategy named {name}")
        ids.append(matches[0])
    if len(ids) != 2 or ids[0] == ids[1]:
        raise ValueError("Expected two distinct RMS IDs")
    return ids


def _has_table(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _analyzer(client):
    reply = client.analyzerstatus()
    if (
        reply.get("status") != "success"
        or reply["data"].get("analyze_mode") is not True
        or reply["data"].get("mode") != "analyze"
    ):
        raise RuntimeError("Analyzer mode required")


def _check_config(reply, sid, side, rms):
    data = reply["data"]
    expected = dict(
        id=sid,
        underlying="NIFTY",
        underlying_exchange="NSE_INDEX",
        product="MIS",
        pricetype="MARKET",
        strategy_kind="batch",
        strategy_type="intraday",
        exit_time=rms["exit_at"],
        scheduler=None,
        overall_sl_mtm=rms["overall_stop_loss"],
        overall_target_mtm=None,
        trail_sl_to_entry=False,
        lock_profit=rms.get("lock_profit"),
        daily_loss_limit_inr=None,
    )
    if (
        reply["status"] != "success"
        or data["live_enabled"] is not False
        or data["entry_time"] not in (None, "09:15")
        or any(k not in data or data[k] != v for k, v in expected.items())
    ):
        raise RuntimeError("RMS configuration mismatch")
    spec = dict(
        option_type=side,
        segment="options",
        position="B",
        lots=rms["lots"],
        expiry="weekly",
        strike_mode="atm",
        atm_offset=rms["strike"],
        risk_unit="percent",
        sl_pts=rms["stop_loss_pct"],
        target_pts=rms["target_pct"],
    )
    (leg,) = data["legs"]
    if rms.get("trail_x") or "trail" in leg:
        spec["trail"] = dict(x=rms.get("trail_x", 0), y=rms.get("trail_y", 0))
    if {k: v for k, v in leg.items() if k != "id"} != spec:
        raise RuntimeError("RMS leg mismatch")


def _reconcile(
    client, ids, rms, day, last_run, *, clock=None, resume=None, rms_names=None
):
    costs = rms.get("fee_reserve", 100) + rms.get("slippage_reserve", 0)
    starts = loss = 0
    busy = False
    seen = {}
    for side, sid in zip(SIDES, ids, strict=True):
        reply = client.strategystatus(strategy_id=sid)
        name = reply["data"].get("name", "")
        if name.startswith("Prism_smoke_"):
            raise RuntimeError("Reserved diagnostic RMS strategy")
        if rms_names is not None and name != rms_names[SIDES.index(side)]:
            raise RuntimeError("RMS name changed during startup")
        _check_config(reply, sid, side, rms)
        data = reply["data"]
        if (
            data["status"] != "stopped"
            or data["current_run_id"] is not None
            or reply["run"] is not None
        ):
            busy = True
        for run in history(client, sid, day):
            started = datetime.fromisoformat(run["started_at"])
            if (
                started.tzinfo is None
                or run["strategy_id"] != sid
                or started.timestamp() > (clock or now)()
            ):
                raise RuntimeError("Unresolved RMS run")
            if started.astimezone(IST).date() == day:
                if run["mode"] != "sandbox" or not isfinite(run["pnl_realized"]):
                    raise RuntimeError("Unexpected RMS run")
                starts += 1
                if run["id"] in seen:
                    raise RuntimeError("Duplicate RMS run")
                seen[run["id"]] = sid
                loss += max(0, -run["pnl_realized"]) + costs
            if not run["stopped_at"]:
                if run["mode"] != "sandbox" or run["id"] != data["current_run_id"]:
                    raise RuntimeError("Unresolved RMS run")
                busy = True
    if last_run is not None and last_run not in seen:
        raise RuntimeError("Previous sandbox start missing from RMS history")
    if last_run is not None and resume is not None:
        resume(client, seen[last_run], last_run)
    if busy:
        return "busy"
    if (
        starts >= rms["max_trades_per_day"]
        or loss + rms["overall_stop_loss"] + costs > rms["max_daily_loss"]
    ):
        return "daily_limit"
    return None


class StaleSignal(RuntimeError):
    pass


def _fresh(close, *, clock=None):
    if not 0 <= (clock or now)() - close <= 5:
        raise StaleSignal("Stale candle")


def _start(client, sid, close, *, before_dispatch=None, clock=None, details=False, journal=None):
    try:
        _analyzer(client)
        _fresh(close, clock=clock)
    except Exception:
        if before_dispatch is not None:
            before_dispatch()
        raise
    if journal is not None:
        db, ids = journal
        day = datetime.fromtimestamp(close, IST).date().isoformat()
        (owner,) = db.execute(
            "SELECT owner FROM owners WHERE day=? AND sid=?", (day, sid)
        ).fetchone()
        with db:
            db.execute("INSERT INTO dispatches VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (day, close, *ids, sid, owner))
        try:
            _fresh(close, clock=clock)
        except StaleSignal:
            with db:
                db.execute("DELETE FROM dispatches WHERE ce=? AND pe=? AND candle=?",
                           (*ids, close))
            if before_dispatch is not None:
                before_dispatch()
            raise
    reply = client.strategystart(strategy_id=sid, mode="sandbox")
    if (
        reply.get("status") != "success"
        or reply.get("mode") != "sandbox"
        or type(reply.get("run_id")) is not int
        or reply["run_id"] <= 0
        or len(reply.get("legs", [])) != 1
        or reply["legs"][0].get("ok") is not True
        or reply["legs"][0].get("acknowledged") is not True
    ):
        raise RuntimeError(
            "Unconfirmed sandbox start. Inspect OpenAlgo before restarting"
        )
    result = dict(run_id=reply["run_id"], symbol=reply["legs"][0]["symbol"]) if details else reply["run_id"]
    if journal is not None:
        with db:
            db.execute("UPDATE dispatches SET run_id=? WHERE ce=? AND pe=? AND candle=?",
                       (reply["run_id"], *ids, close))
    return result
