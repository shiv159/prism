"""Local OpenAlgo runner. Only a session-bound pair may receive sandbox starts."""

from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
from time import sleep, time as now
from urllib.parse import urlsplit

import pandas as pd

from prism.plugin_runtime import Runtime, check_session_dates, resample_minutes


IST = timezone(timedelta(hours=5, minutes=30))
SIDES = ("CE", "PE")


def _environment():
    url = urlsplit(os.environ["OPENALGO_HOST"])
    name = os.environ["STRATEGY_ID"]
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)
        or not os.environ["OPENALGO_API_KEY"].strip()
        or url.scheme not in ("http", "https")
        or url.hostname not in ("localhost", "127.0.0.1", "::1")
        or not url.port
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("Invalid Analyzer environment")
    return name


def _analyzer(client):
    reply = client.analyzerstatus()
    if (
        reply.get("status") != "success"
        or reply["data"].get("analyze_mode") is not True
        or reply["data"].get("mode") != "analyze"
    ):
        raise RuntimeError("Analyzer mode required")


def _history_error(symbol, interval, reply):
    if isinstance(reply, dict):
        parts = []
        for field in ("error_type", "code", "status"):
            value = reply.get(field)
            if value not in (None, ""):
                parts.append(str(value))
        message = reply.get("message")
        if message not in (None, ""):
            parts.append(str(message))
        reason = "; ".join(parts) or "unknown_error"
    else:
        reason = f"expected timezone-aware DataFrame, got {type(reply).__name__}"
    api_key = os.environ.get("OPENALGO_API_KEY", "").strip()
    if api_key:
        reason = reason.replace(api_key, "[redacted]")
    reason = re.sub(
        r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[^\s\"',;}]+",
        r"\1[redacted]",
        reason,
    )
    reason = re.sub(
        r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}",
        r"\1 [redacted]",
        reason,
    )
    reason = re.sub(
        r"(?i)([\"']?(?:x[-_])?(?:api[-_]?key|access[-_]?token|refresh[-_]?token|auth[-_]?token|id[-_]?token|password|passwd|secret(?:[-_]?key)?|webhook[-_]?token|client[-_]?secret|authorization|cookie|set[-_]cookie|token)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s&;,}\"']+)",
        r"\1[redacted]",
        reason,
    )
    if len(reason) > 240:
        reason = reason[:237] + "..."
    return f"OpenAlgo history request failed for {symbol} ({interval}): {reason}"


def _bars(raw, opening, close):
    if (
        not isinstance(raw, pd.DataFrame)
        or not isinstance(raw.index, pd.DatetimeIndex)
        or raw.index.tz is None
        or raw.index.hasnans
    ):
        raise ValueError("Expected timezone-aware NIFTY history")
    frame = raw.rename(columns=str.lower).sort_index()
    frame = frame.loc[
        (frame.index >= pd.Timestamp(opening, unit="s", tz="UTC"))
        & (frame.index < pd.Timestamp(close, unit="s", tz="UTC"))
    ].copy()
    expected = range(opening, close, 60)
    if [t.timestamp() for t in frame.index] != list(expected):
        raise ValueError("Incomplete or duplicate NIFTY bars")
    if "volume" not in frame:
        frame["volume"] = 0
    frame = frame[["open", "high", "low", "close", "volume"]].astype(float)
    for o, h, low, c, v in frame.itertuples(index=False, name=None):
        if (
            not all(map(isfinite, (o, h, low, c, v)))
            or v < 0
            or low <= 0
            or low > min(o, c)
            or h < max(o, c)
        ):
            raise ValueError("Invalid NIFTY candle")
    frame["ts"] = expected
    return frame[["open", "high", "low", "close", "volume", "ts"]].reset_index(
        drop=True
    )


class _Reads:
    """Keep plugin history pinned to the current decision's completed minutes."""

    def __init__(self, client, ids=None):
        self.client = client
        self.ids = dict(zip(SIDES, ids or ()))
        self.expiry = None

    def __getattr__(self, key):
        return getattr(self.client, key)

    def quotes(self, symbol, exchange):
        return self.client.quotes(symbol=symbol, exchange=exchange)

    def optionchain(
        self,
        underlying="NIFTY",
        exchange="NSE_INDEX",
        expiry_date=None,
        strike_count=None,
    ):
        if (underlying, exchange) != ("NIFTY", "NSE_INDEX"):
            raise ValueError("Only NIFTY supported")
        if expiry_date is None:
            if self.expiry is None:
                reply = self.client.expiry(
                    symbol=underlying, exchange="NFO", instrumenttype="options"
                )
                if reply["status"] != "success":
                    raise RuntimeError("NIFTY expiries unavailable")
                day = datetime.fromtimestamp(now(), IST).date()
                dates = []
                for raw in reply["data"]:
                    value = raw.replace("-", "")
                    date = datetime.strptime(
                        value, "%d%b%Y" if len(value) == 9 else "%d%b%y"
                    ).date()
                    if date >= day:
                        dates.append(date)
                if not dates:
                    raise RuntimeError("No current NIFTY expiry")
                self.expiry = min(dates).strftime("%d%b%y").upper()
            expiry_date = self.expiry
        return self.client.optionchain(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            strike_count=strike_count,
        )

    def _pair(self, strategy_id):
        if not self.ids:
            raise ValueError("RMS reads require bound strategy IDs")
        if strategy_id is None:
            return self.ids.items()
        if strategy_id not in self.ids:
            raise ValueError("Expected CE or PE")
        return [(strategy_id, self.ids[strategy_id])]

    def strategyruns(self, strategy_id=None, limit=100):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid RMS run limit")
        day = datetime.fromtimestamp(now(), IST).date()
        rows = []
        for side, sid in self._pair(strategy_id):
            reply = self.client.strategyruns(strategy_id=sid, limit=limit)
            if reply["status"] != "success":
                raise RuntimeError("RMS history unavailable")
            for run in reply["data"]:
                started = datetime.fromisoformat(run["started_at"])
                if started.tzinfo is None:
                    raise RuntimeError("Invalid RMS start time")
                if started.astimezone(IST).date() == day:
                    rows.append(dict(run, side=side))
        rows.sort(
            key=lambda row: datetime.fromisoformat(row["started_at"]), reverse=True
        )
        return dict(status="success", data=rows[:limit])

    def strategystatus(self, strategy_id=None):
        active = None
        for side, sid in self._pair(strategy_id):
            reply = self.client.strategystatus(strategy_id=sid)
            if reply["status"] != "success":
                raise RuntimeError("RMS status unavailable")
            if reply["run"] is not None:
                if active is not None:
                    raise RuntimeError("Multiple active RMS runs")
                active = dict(reply["run"], side=side)
            elif (
                reply["data"]["status"] != "stopped"
                or reply["data"]["current_run_id"] is not None
            ):
                raise RuntimeError("Unresolved RMS status")
        return dict(
            status="success",
            data=dict(
                status="running" if active else "stopped",
                current_run_id=active["id"] if active else None,
            ),
            run=active,
        )

    def history(
        self,
        symbol="NIFTY",
        exchange="NSE_INDEX",
        interval="1m",
        start_date=None,
        end_date=None,
        source="api",
    ):
        if not re.fullmatch(r"[1-9]\d*m", interval):
            raise ValueError("Expected minute interval")
        close = pd.Timestamp(int(self.frame.ts.iloc[-1]) + 60, unit="s", tz=IST)
        day = close.date().isoformat()
        check_session_dates(day, start_date, end_date)
        if (symbol, exchange) == ("NIFTY", "NSE_INDEX"):
            df = self.frame.copy()
            df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
        elif exchange == "NFO":
            df = self.client.history(
                symbol=symbol,
                exchange=exchange,
                interval="1m",
                start_date=day,
                end_date=day,
                source="api",
            )
            if not isinstance(df, pd.DataFrame):
                raise ValueError(_history_error(symbol, interval, df))
            if not isinstance(df.index, pd.DatetimeIndex) or df.index.tz is None:
                raise ValueError("Expected timezone-aware option history")
            df = df.loc[
                (df.index >= close.replace(hour=9, minute=15)) & (df.index < close)
            ].sort_index()
            if (
                df.empty
                or df.index.has_duplicates
                or not df.index.floor("min").equals(df.index)
            ):
                raise ValueError("Invalid option history")
            df = df.rename(columns=str.lower)
            if "volume" not in df:
                df["volume"] = float("nan")
            df = df[
                ["open", "high", "low", "close", "volume"]
                + [k for k in ("oi", "iv") if k in df]
            ]
        else:
            raise ValueError("Unavailable history")
        df.index = df.index.tz_convert(IST).rename("timestamp")
        if start_date or end_date:
            df = df.loc[start_date:end_date]
        return resample_minutes(df, interval)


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
        or any(data[k] != v for k, v in expected.items())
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


def _reconcile(client, ids, rms, day, last_run):
    costs = rms.get("fee_reserve", 100) + rms.get("slippage_reserve", 0)
    starts = loss = 0
    busy = False
    seen = set()
    for side, sid in zip(SIDES, ids, strict=True):
        reply = client.strategystatus(strategy_id=sid)
        _check_config(reply, sid, side, rms)
        data = reply["data"]
        if (
            data["status"] != "stopped"
            or data["current_run_id"] is not None
            or reply["run"] is not None
        ):
            busy = True
        history = client.strategyruns(strategy_id=sid, limit=100)
        if history["status"] != "success" or len(history["data"]) >= 100:
            raise RuntimeError("Incomplete RMS history")
        for run in history["data"]:
            started = datetime.fromisoformat(run["started_at"])
            if (
                started.tzinfo is None
                or run["strategy_id"] != sid
                or started.timestamp() > now()
            ):
                raise RuntimeError("Unresolved RMS run")
            if started.astimezone(IST).date() == day:
                if run["mode"] != "sandbox" or not isfinite(run["pnl_realized"]):
                    raise RuntimeError("Unexpected RMS run")
                starts += 1
                seen.add(run["id"])
                loss += max(0, -run["pnl_realized"]) + costs
            if not run["stopped_at"]:
                if run["mode"] != "sandbox" or run["id"] != data["current_run_id"]:
                    raise RuntimeError("Unresolved RMS run")
                busy = True
    if last_run is not None and last_run not in seen:
        raise RuntimeError("Previous sandbox start missing from RMS history")
    if busy:
        return "busy"
    if (
        starts >= rms["max_trades_per_day"]
        or loss + rms["overall_stop_loss"] + costs > rms["max_daily_loss"]
    ):
        return "daily_limit"
    return None


def _fresh(close):
    if not 0 <= now() - close <= 5:
        raise RuntimeError("Stale candle")


def _start(client, sid, close, *, before_dispatch=None):
    try:
        _analyzer(client)
        _fresh(close)
    except Exception:
        if before_dispatch is not None:
            before_dispatch()
        raise
    reply = client.strategystart(strategy_id=sid, mode="sandbox")
    if (
        reply.get("status") != "success"
        or reply.get("mode") != "sandbox"
        or not reply.get("run_id")
        or len(reply.get("legs", [])) != 1
        or reply["legs"][0].get("ok") is not True
        or reply["legs"][0].get("acknowledged") is not True
    ):
        raise RuntimeError(
            "Unconfirmed sandbox start. Inspect OpenAlgo before restarting"
        )
    return reply["run_id"]


def _session(db, name, client, source, rms, day, ids):
    db.execute("""CREATE TABLE IF NOT EXISTS checkpoint (
        name TEXT, day TEXT, version TEXT, ts INTEGER, state TEXT,
        pending INTEGER, run_id INTEGER, PRIMARY KEY(name, day))""")
    date = day.isoformat()
    version = sha256(
        json.dumps([1, source, rms, ids], sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    key = (name, date)
    previous = db.execute(
        "SELECT version, ts, state, pending, run_id FROM checkpoint "
        "WHERE name=? AND day=?",
        key,
    ).fetchone()
    last = state = run_id = None
    if previous:
        saved, last, payload, pending, run_id = previous
        if saved != version or pending:
            raise RuntimeError(
                "Changed plugin or unconfirmed start. Inspect checkpoint and RMS runs"
            )
        state = json.loads(payload)
    if ids:
        _reconcile(client, ids, rms, day, run_id)
    reads = _Reads(client, ids)
    runtime = Runtime(source, reads, state)
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = int(datetime.combine(day, time(15, 30), IST).timestamp())
    close = max(opening, int(now() // 60) * 60) + 60
    if ids and close != (opening + 60 if last is None else last + 120):
        raise RuntimeError("Gap in sandbox plugin state")
    while close <= end:
        sleep(max(0, close + 2 - now()))
        _analyzer(client)
        raw = client.history(
            symbol="NIFTY",
            exchange="NSE_INDEX",
            interval="1m",
            start_date=date,
            end_date=date,
            source="api",
        )
        if not isinstance(raw, pd.DataFrame):
            raise ValueError(_history_error("NIFTY", "1m", raw))
        frame = _bars(raw, opening, close)
        reads.frame = frame
        ts = close - 60
        _fresh(close)
        signal = runtime.step(ts, frame)
        if signal is not None and signal not in SIDES:
            raise ValueError("Invalid plugin decision")
        reason = "log_only"
        if ids and signal:
            reason = (
                "cutoff"
                if datetime.fromtimestamp(close, IST).time()
                >= time.fromisoformat(rms["entry_until"])
                else _reconcile(client, ids, rms, day, run_id)
            )
        _fresh(close)
        # Commit state and claim this minute before dispatch. A timeout leaves a durable interlock.
        with db:
            row = db.execute(
                """INSERT INTO checkpoint VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name, day) DO UPDATE SET ts=excluded.ts, state=excluded.state,
                pending=excluded.pending WHERE version=excluded.version AND ts=? AND pending=0""",
                (
                    *key,
                    version,
                    ts,
                    json.dumps(runtime.state, allow_nan=False),
                    reason is None,
                    run_id,
                    last,
                ),
            )
            if row.rowcount != 1:
                raise RuntimeError("Concurrent or duplicate plugin runner")
        if reason is None:
            def _clear_pre_dispatch():
                with db:
                    db.execute(
                        "UPDATE checkpoint SET pending=0 "
                        "WHERE name=? AND day=? AND ts=? AND pending=1",
                        (*key, ts),
                    )

            run_id = _start(
                client,
                ids[SIDES.index(signal)],
                close,
                before_dispatch=_clear_pre_dispatch,
            )
            with db:
                db.execute(
                    "UPDATE checkpoint SET pending=0, run_id=? WHERE name=? AND day=?",
                    (run_id, *key),
                )
            reason = dict(mode="sandbox", run_id=run_id)
        print(
            json.dumps(dict(strategy=name, ts=ts, signal=signal, execution=reason)),
            flush=True,
        )
        last = ts
        close += 60


def host(source: str, rms: dict, session: str | None = None, ids: list | None = None):
    day = datetime.fromtimestamp(now(), IST).date()
    if session is not None and session != day.isoformat():
        print("Outside authorized Analyzer session", flush=True)
        return
    if ids is not None and (
        not session
        or len(ids) != 2
        or any(type(x) is not int or x <= 0 for x in ids)
        or ids[0] == ids[1]
    ):
        raise ValueError("Sandbox requires bound date and distinct CE and PE IDs")
    name = _environment()
    from openalgo import api

    client = api(
        api_key=os.environ["OPENALGO_API_KEY"],
        host=os.environ["OPENALGO_HOST"],
        timeout=5,
    )
    try:
        _analyzer(client)
        folder = Path.home() / ".prism"
        folder.mkdir(exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(folder / "plugin-host.sqlite3")) as db:
            _session(db, name, client, source, rms, day, ids)
    finally:
        client.client.close()
