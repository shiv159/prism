"""Shared sandbox pair contract and start interlocks."""

from contextlib import closing, contextmanager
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
def ownership(ids, day, owner):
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
        with db:
            for sid in ids:
                key = (str(day), sid)
                db.execute(
                    "INSERT OR IGNORE INTO owners VALUES (?, ?, ?, ?, ?)",
                    (*key, ce, pe, owner),
                )
                row = db.execute(
                    "SELECT ce, pe, owner FROM owners WHERE day=? AND sid=?", key
                ).fetchone()
                if row != (ce, pe, owner):
                    raise RuntimeError("RMS pair already assigned")
        # Separate lock database lets unrelated pairs run concurrently.
        with closing(
            sqlite3.connect(folder / f"pair-{ce}-{pe}.sqlite3", timeout=0)
        ) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise RuntimeError("Concurrent RMS runner") from exc
            yield db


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
    client, ids, rms, day, last_run, *, clock=None, diagnostic=False, resume=None
):
    costs = rms.get("fee_reserve", 100) + rms.get("slippage_reserve", 0)
    starts = loss = 0
    busy = False
    seen = {}
    for side, sid in zip(SIDES, ids, strict=True):
        reply = client.strategystatus(strategy_id=sid)
        name = reply["data"].get("name", "")
        if diagnostic:
            if name != f"Prism_smoke_{side}":
                raise RuntimeError("Expected a dedicated diagnostic pair")
        elif name.startswith("Prism_smoke_"):
            raise RuntimeError("Reserved diagnostic RMS strategy")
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


def _start(client, sid, close, *, before_dispatch=None, clock=None, details=False):
    try:
        _analyzer(client)
        _fresh(close, clock=clock)
    except Exception:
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
    if details:
        return dict(run_id=reply["run_id"], symbol=reply["legs"][0]["symbol"])
    return reply["run_id"]
