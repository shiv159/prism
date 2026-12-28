"""Local OpenAlgo runner. Only a session-bound pair may receive sandbox starts."""

from contextlib import closing, nullcontext
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
from time import perf_counter, sleep, time as now
from urllib.parse import urlsplit

import pandas as pd

from prism.rms import (
    _analyzer,
    _check_config as _check_config,
    _reconcile as reconcile,
    _start as start,
    _fresh as fresh,
    ownership,
    find_pair,
)
from prism.plugin_runtime import Runtime, check_session_dates, resample_minutes
from prism.rms import StaleSignal
from prism.run_monitor import monitor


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
        self.historical = False
        self._option_cache = {}
        self._cache_boundary = None
        self.replay_through = None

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
            # Historical prefixes share a frozen input. Every new live minute
            # gets its own snapshot, even if the last decision arrived late.
            boundary = self.replay_through or close
            if self._cache_boundary != boundary:
                self._option_cache.clear()
                self._cache_boundary = boundary
            if symbol not in self._option_cache:
                self._option_cache[symbol] = self.client.history(
                    symbol=symbol,
                    exchange=exchange,
                    interval="1m",
                    start_date=day,
                    end_date=day,
                    source="api",
                )
            df = self._option_cache[symbol]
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
            if self.historical:
                start = close.replace(hour=9, minute=15)
                if not df.index.tz_convert(IST).equals(
                    pd.date_range(start, close, freq="min", inclusive="left")
                ):
                    raise ValueError("Incomplete historical option candles")
                for o, h, low, c in df[["open", "high", "low", "close"]].itertuples(
                    index=False, name=None
                ):
                    if (
                        not all(map(isfinite, (o, h, low, c)))
                        or low <= 0
                        or low > min(o, c)
                        or h < max(o, c)
                    ):
                        raise ValueError("Invalid historical option candle")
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


def _reconcile(client, ids, rms, day, last_run, *, rms_names=None):
    return reconcile(client, ids, rms, day, last_run, clock=now, rms_names=rms_names)


def _fresh(close):
    fresh(close, clock=now)


def _start(client, sid, close, *, before_dispatch=None, journal=None):
    return start(client, sid, close, before_dispatch=before_dispatch, clock=now, journal=journal)


class _DecisionReads:
    """Runtime binds these methods once, including across generator yields."""

    def __init__(self, reads):
        self.reads = reads
        self.failed = None
        self.prefix_digest = sha256()
        self.recorded = []

    def __getattr__(self, key):
        def read(*args, **kwargs):
            try:
                self.reads.historical |= not 0 <= now() - self.close <= 5
                if key == "history":
                    frame = self.reads.history(*args, **kwargs)
                    exchange = args[1] if len(args) > 1 else kwargs.get("exchange")
                    if exchange == "NFO":
                        # Generator locals may depend on a single option observation.
                        # Bind the exact request and the visible result before the
                        # strategy can mutate it, excluding all future minutes.
                        schema = list(zip(frame.columns, map(str, frame.dtypes)))
                        self.prefix_digest.update(
                            json.dumps(
                                [args, kwargs, schema, len(frame)], sort_keys=True
                            ).encode()
                        )
                        rows = pd.util.hash_pandas_object(frame, index=True)
                        self.prefix_digest.update(rows.to_numpy(dtype="<u8").tobytes())
                    return frame
                request = json.dumps(
                    [key, args, kwargs], sort_keys=True, allow_nan=False
                )
                if self.reads.historical:
                    expected, response = self.observations.pop(0)
                    if request != expected:
                        raise RuntimeError("Observation request mismatch")
                    return json.loads(response)
                result = getattr(self.reads, key)(*args, **kwargs)
                if not 0 <= now() - self.close <= 5:
                    raise RuntimeError("Late SDK response")
                # Snapshot before handing the result to possibly mutating plugin code.
                response = json.dumps(result, allow_nan=False)
                if json.loads(response) != result:
                    raise ValueError("SDK response cannot be round-tripped")
                self.recorded.append((request, response))
                return result
            except Exception as exc:
                # A plugin catching SDK exceptions cannot authorize a partial replay.
                self.failed = RuntimeError(f"Unavailable historical input for {key}")
                raise self.failed from exc

        return read

    def step(self, runtime, frame, historical, observations=None):
        self.reads.frame = frame
        self.reads.historical = historical
        self.observations = observations or []
        self.recorded = []
        ts = int(frame.ts.iloc[-1])
        self.close = ts + 60
        self.prefix_digest.update(frame.to_numpy(dtype="<f8").tobytes())
        signal = runtime.step(ts, frame, state_only=historical and not observations)
        if self.failed:
            raise self.failed
        if self.observations:
            raise RuntimeError("Unused historical SDK observations")
        return signal


def _minutes(client, date, opening, close):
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
    return _bars(raw, opening, close)


def _session(db, name, client, source, rms, day, ids, *, journal=None, rms_names=None):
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
        reconcile(client, ids, rms, day, run_id, clock=now, resume=monitor, rms_names=rms_names)
        db.execute("""CREATE TABLE IF NOT EXISTS plugin_observations (
            name TEXT, day TEXT, version TEXT, ts INTEGER, payload TEXT,
            PRIMARY KEY(name, day, version, ts))""")
        db.execute("""CREATE TABLE IF NOT EXISTS replay_digest (
            name TEXT, day TEXT, digest TEXT, PRIMARY KEY(name, day))""")
        prior_digest = db.execute(
            "SELECT digest FROM replay_digest WHERE name=? AND day=?", key
        ).fetchone()
    sdk = _Reads(client, ids)
    reads = _DecisionReads(sdk) if ids else sdk
    runtime = Runtime(source, reads, None if ids else state)

    def checkpoint(ts, *, pending):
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
                    pending,
                    run_id,
                    last,
                ),
            )
            if row.rowcount != 1:
                raise RuntimeError("Concurrent or duplicate plugin runner")
            if ids:
                db.execute("""CREATE TABLE IF NOT EXISTS checkpoint_pairs (
                    name TEXT, day TEXT, ce INTEGER NOT NULL, pe INTEGER NOT NULL,
                    PRIMARY KEY(name, day))""")
                db.execute("INSERT OR REPLACE INTO checkpoint_pairs VALUES (?, ?, ?, ?)",
                           (*key, *ids))
                db.execute(
                    "INSERT OR REPLACE INTO replay_digest VALUES (?, ?, ?)",
                    (*key, reads.prefix_digest.hexdigest()),
                )
            if ids and reads.recorded:
                db.execute(
                    "INSERT INTO plugin_observations VALUES (?, ?, ?, ?, ?)",
                    (*key, version, ts, json.dumps(reads.recorded)),
                )

    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    end = int(datetime.combine(day, time(15, 30), IST).timestamp())
    through = min(end, max(opening, int(now() // 60) * 60))
    if last is not None and (last < opening or last >= through or last % 60):
        raise RuntimeError("Invalid checkpoint minute")
    # A JSON checkpoint cannot restore generator locals. Rebuild the same stream
    # before waiting for the next close, checking state at the saved boundary.
    if ids and through > opening:
        _analyzer(client)
        began = perf_counter()
        prefix = _minutes(client, date, opening, through)
        sdk.replay_through = through
        fetched = perf_counter()
        for i, ts in enumerate(range(opening, through, 60), 1):
            saved_reads = db.execute(
                "SELECT payload FROM plugin_observations WHERE name=? AND day=? AND version=? AND ts=?",
                (*key, version, ts),
            ).fetchone()
            if saved_reads and (last is None or ts > last):
                raise RuntimeError("Uncommitted historical SDK observations")
            signal = reads.step(
                runtime,
                prefix.iloc[:i],
                historical=True,
                observations=json.loads(saved_reads[0]) if saved_reads else [],
            )
            if ts == last and runtime.state != state:
                raise RuntimeError("Replay disagrees with checkpoint state")
            if ts == last and prior_digest != (reads.prefix_digest.hexdigest(),):
                raise RuntimeError("Revised or unverified candle history at checkpoint")
            if last is None or ts > last:
                print(
                    json.dumps(
                        dict(strategy=name, ts=ts, signal=signal, execution="replay")
                    ),
                    flush=True,
                )
        sdk.replay_through = None
        if last != through - 60:
            checkpoint(through - 60, pending=False)
            last = through - 60
        print(
            json.dumps(
                dict(
                    strategy=name,
                    execution="recovered",
                    through=through,
                    timing_ms=dict(
                        history=(fetched - began) * 1000,
                        replay=(perf_counter() - fetched) * 1000,
                    ),
                )
            ),
            flush=True,
        )
    close = through + 60
    while close <= end:
        sleep(max(0, close + 2 - now()))
        began = perf_counter()
        _analyzer(client)
        checked = perf_counter()
        frame = _minutes(client, date, opening, close)
        fetched = perf_counter()
        ts = close - 60
        stale = not 0 <= now() - close <= 5
        if ids:
            signal = reads.step(runtime, frame, historical=stale)
        else:
            _fresh(close)
            sdk.frame = frame
            signal = runtime.step(ts, frame)
        evaluated = perf_counter()
        if signal is not None and signal not in SIDES:
            raise ValueError("Invalid plugin decision")
        reason = "no_signal" if ids else "log_only"
        if ids and signal and not stale and 0 <= now() - close <= 5:
            reason = (
                "cutoff"
                if datetime.fromtimestamp(close, IST).time()
                >= time.fromisoformat(rms["entry_until"])
                else _reconcile(client, ids, rms, day, run_id, rms_names=rms_names)
            )
        reconciled = perf_counter()
        if stale or not 0 <= now() - close <= 5:
            reason = "stale"
        # Commit state and claim this minute before dispatch. A timeout leaves a durable interlock.
        checkpoint(ts, pending=reason is None)
        committed = perf_counter()
        if reason is None:

            def _clear_pre_dispatch():
                with db:
                    db.execute(
                        "UPDATE checkpoint SET pending=0 "
                        "WHERE name=? AND day=? AND ts=? AND pending=1",
                        (*key, ts),
                    )

            try:
                run_id = _start(
                    client,
                    ids[SIDES.index(signal)],
                    close,
                    before_dispatch=_clear_pre_dispatch,
                    journal=journal,
                )
            except StaleSignal:
                reason = "stale"
            else:
                with db:
                    db.execute(
                        "UPDATE checkpoint SET pending=0, run_id=? WHERE name=? AND day=?",
                        (run_id, *key),
                    )
                reason = dict(mode="sandbox", run_id=run_id)
                monitor(client, ids[SIDES.index(signal)], run_id)
        timing_ms = dict(
            analyzer=(checked - began) * 1000,
            history=(fetched - checked) * 1000,
            evaluate=(evaluated - fetched) * 1000,
            reconcile=(reconciled - evaluated) * 1000,
            checkpoint=(committed - reconciled) * 1000,
            dispatch=(perf_counter() - committed) * 1000,
        )
        print(
            json.dumps(
                dict(
                    strategy=name,
                    ts=ts,
                    signal=signal,
                    execution=reason,
                    timing_ms=timing_ms,
                )
            ),
            flush=True,
        )
        last = ts
        close += 60


def host(source: str, rms: dict, session: str | None = None, ids: list | None = None, *, sandbox_mode: str | None = None, rms_names=None):
    day = datetime.fromtimestamp(now(), IST).date()
    if ids is not None and rms_names is not None:
        raise ValueError("Choose one RMS binding")
    if sandbox_mode is not None and (
            sandbox_mode not in ("none", "single_date", "recurring")
            or (session is not None) != (sandbox_mode == "single_date")
            or (ids is not None or rms_names is not None) != (sandbox_mode != "none")):
        raise ValueError("Invalid sandbox mode or RMS binding")
    if session is not None and session != day.isoformat():
        print("Outside authorized Analyzer session", flush=True)
        return
    if ids is not None and (
        (session is None and sandbox_mode != "recurring")
        or not isinstance(ids, list)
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
        if rms_names is not None:
            ids = find_pair(client, rms_names)
            reconcile(client, ids, rms, day, None, clock=now, rms_names=rms_names)
        elif ids:
            _reconcile(client, ids, rms, day, None)
        claim = ownership(ids, day, "plugin:" + name, rms_names=rms_names) if ids else nullcontext()
        with claim as pair_db, closing(sqlite3.connect(folder / "plugin-host.sqlite3")) as db:
            _session(db, name, client, source, rms, day, ids,
                     journal=(pair_db, ids) if ids else None, rms_names=rms_names)
    finally:
        client.client.close()
