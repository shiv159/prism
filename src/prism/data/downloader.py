"""Read-only Dhan v2 historical probe and download-once DuckDB writer."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import time as time_mod

import duckdb
import httpx

from prism.credentials import DhanCreds
from prism.data import dhan_manifest
from prism.lock import FileLock

ALLOWED_ENDPOINTS = frozenset(
    {
        "https://api.dhan.co/v2/charts/intraday",
        "https://api.dhan.co/v2/charts/rollingoption",
    }
)
MAX_GATE1_REQUESTS = 10
MIN_SPACING_SECONDS = 0.26
_IST = timezone(timedelta(hours=5, minutes=30))
_MARKET_OPEN = time(8, 55)
_MARKET_CLOSE = time(16, 0)

_DHAN_ERROR_MAP = {
    "805": "rate limit exceeded (5 req/s or 100,000/day Data API quota)",
    "806": "Data API plan is not active on this Dhan account",
    "807": "authentication failed: access token expired",
    "808": "authentication failed: invalid client ID or token",
    "809": "authentication failed: invalid token",
    "810": "authentication failed: client ID invalid",
    "RL001": "rate limit exceeded (RL001: 5 req/s or 100,000/day Data API quota)",
    "DH-901": "authentication failed (DH-901: invalid or expired access token)",
    "DH-902": "Data API plan is not active or unauthorized (DH-902)",
    "DH-904": "rate limit exceeded or temporary throttling (DH-904)",
    "DH-906": "request rejected or invalid token (DH-906)",
    "DH-911": "static IP rejected or required (DH-911; read-only data APIs do not require static IP)",
}


def map_dhan_error(code: str | int | None, fallback: str = "Dhan API error") -> str:
    if code is None:
        return fallback
    key = str(code).strip()
    return _DHAN_ERROR_MAP.get(key, f"{fallback} (code={key})")


def stage1_strike_offsets(max_abs_offset: int, *, is_near_expiry: bool = True) -> range:
    """Unconditional Stage 1 strike floor with zero full-day high/low lookahead."""
    cap = 10 if is_near_expiry else 3
    half = min(cap, max(5, abs(int(max_abs_offset)) + 2))
    return range(-half, half + 1)


def _check_market_hours(now_ist: datetime | None, *, allow_market_hours: bool) -> None:
    if allow_market_hours:
        return
    current = (now_ist or datetime.now(_IST)).astimezone(_IST)
    if current.weekday() < 5 and _MARKET_OPEN <= current.time() <= _MARKET_CLOSE:
        raise RuntimeError(
            "Refusing Dhan historical probe during market hours (08:55-16:00 IST Mon-Fri) "
            "without explicit override."
        )


def _params_hash(endpoint: str, params: dict) -> str:
    blob = json.dumps({"endpoint": endpoint, "params": params}, sort_keys=True).encode("utf-8")
    return sha256(blob).hexdigest()


def _normalize_ts_list(values: list) -> list[int]:
    normalized = []
    for raw in values:
        ts = int(raw)
        if ts % 60 != 0:
            raise ValueError(f"Expected UTC epoch minute timestamp divisible by 60, got {ts}")
        normalized.append(ts)
    return normalized


def _extract_error_info(response: httpx.Response, creds: DhanCreds) -> tuple[str | None, str | None]:
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    code = payload.get("errorCode") or payload.get("code")
    msg = payload.get("errorMessage") or payload.get("message")
    if msg is not None:
        msg = str(msg).replace(creds.access_token, "<redacted>").replace(creds.client_id, "<redacted>")[:200]
    return (str(code) if code is not None else None), msg


def _write_reports(ledger_dir: Path, summary: dict) -> None:
    (ledger_dir / "report.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    lines = [
        "# Dhan Historical Validation Report",
        "",
        f"- **Status:** {summary['status']}",
        f"- **Confirmed requests:** {summary['confirmed']} / {summary['planned']}",
        f"- **Budget cap:** {summary['max_requests']}",
        f"- **Stopped reason:** {summary['stopped_reason'] or 'none'}",
        f"- **Credential fingerprint:** `{summary['credential_fingerprint']}`",
        "",
        "| # | Route | Underlying | Day | Rows | Outcome |",
        "|---|---|---|---|---|---|",
    ]
    for item in summary["cases"]:
        lines.append(
            f"| {item['attempt']} | {item['route']} | {item.get('underlying', '')} | "
            f"{item.get('day', '')} | {item.get('rows', 0)} | {item['outcome']} |"
        )
    lines.extend(
        [
            "",
            "> Note: Raw REST `intraday` calls send string `oi: \"false\"` matching `dhan-api-docs.md`.",
            "> Note: Credentials and HTTP auth headers are redacted from all ledger and report files.",
            "",
        ]
    )
    (ledger_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def run_probe(
    creds: DhanCreds,
    cases: list[dict],
    ledger_dir: Path | str,
    *,
    max_requests: int = MAX_GATE1_REQUESTS,
    min_spacing_s: float = MIN_SPACING_SECONDS,
    transport: httpx.BaseTransport | None = None,
    check_market_hours: bool = True,
    now_ist: datetime | None = None,
    allow_market_hours: bool = False,
    pause_fn=time_mod.sleep,
) -> dict:
    """Execute up to 10 read-only historical requests with zero retries and exclusive JSONL ledger."""
    if not (1 <= max_requests <= MAX_GATE1_REQUESTS):
        raise ValueError(f"max_requests must be between 1 and {MAX_GATE1_REQUESTS}, got {max_requests}")
    if len(cases) > max_requests:
        raise ValueError(f"Case count {len(cases)} exceeds budget cap {max_requests}")

    _check_market_hours(now_ist, allow_market_hours=allow_market_hours if check_market_hours else True)

    # Validate every route and URL BEFORE opening the ledger or sending any request.
    planned_requests: list[tuple[dict, str, dict]] = []
    for case in cases:
        endpoint, body = dhan_manifest.request(case)
        if endpoint not in ALLOWED_ENDPOINTS:
            raise ValueError(f"Blocked non-historical endpoint: {endpoint}")
        planned_requests.append((case, endpoint, body))

    out_dir = Path(ledger_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / "ledger.jsonl"

    results: list[dict] = []
    case_summaries: list[dict] = []
    stopped_reason: str | None = None
    confirmed = 0

    with (
        ledger_path.open("x", encoding="utf-8") as ledger,
        httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=15.0,
        ) as client,
    ):
        def record(**fields) -> None:
            ledger.write(json.dumps(fields, sort_keys=True) + "\n")
            ledger.flush()
            os.fsync(ledger.fileno())

        for idx, (case, endpoint, body) in enumerate(planned_requests, 1):
            if idx > 1 and min_spacing_s > 0:
                pause_fn(min_spacing_s)

            req_hash = _params_hash(endpoint, body)
            record(
                attempt=idx,
                endpoint=endpoint,
                params_hash=req_hash,
                params=body,
                headers={"access-token": "<redacted>"},
            )
            try:
                response = client.post(
                    endpoint,
                    json=body,
                    headers={"access-token": creds.access_token},
                )
            except httpx.HTTPError as exc:
                stopped_reason = f"transport error: {type(exc).__name__}"
                record(attempt=idx, stop=stopped_reason)
                case_summaries.append(
                    {
                        "attempt": idx,
                        "route": case["route"],
                        "underlying": case.get("underlying"),
                        "day": case.get("day"),
                        "rows": 0,
                        "outcome": stopped_reason,
                    }
                )
                break

            if response.status_code != 200:
                err_code, err_msg = _extract_error_info(response, creds)
                mapped = map_dhan_error(err_code, fallback=f"HTTP {response.status_code}")
                stopped_reason = f"HTTP {response.status_code}: {mapped}" + (f" [{err_msg}]" if err_msg else "")
                record(
                    attempt=idx,
                    status=response.status_code,
                    error_code=err_code,
                    error_message=err_msg,
                    stop=stopped_reason,
                )
                case_summaries.append(
                    {
                        "attempt": idx,
                        "route": case["route"],
                        "underlying": case.get("underlying"),
                        "day": case.get("day"),
                        "rows": 0,
                        "outcome": stopped_reason,
                    }
                )
                break

            try:
                payload = response.json()
                is_rolling = case["route"] == "rollingoption"
                if is_rolling:
                    row = payload["data"][case["side"].lower()]
                    if row is None:
                        raise ValueError("rollingoption side payload is null")
                else:
                    row = payload
                dhan_manifest.validate(row, is_rolling)
                times = _normalize_ts_list(row["timestamp"])
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                stopped_reason = f"schema mismatch: {type(exc).__name__}"
                record(attempt=idx, stop=stopped_reason)
                case_summaries.append(
                    {
                        "attempt": idx,
                        "route": case["route"],
                        "underlying": case.get("underlying"),
                        "day": case.get("day"),
                        "rows": 0,
                        "outcome": stopped_reason,
                    }
                )
                break

            confirmed += 1
            record(
                attempt=idx,
                observed=idx,
                status=200,
                rows=len(times),
                first_ts=times[0],
                last_ts=times[-1],
            )
            results.append(
                {
                    "case": case,
                    "endpoint": endpoint,
                    "params": body,
                    "params_hash": req_hash,
                    "row": row,
                }
            )
            case_summaries.append(
                {
                    "attempt": idx,
                    "route": case["route"],
                    "underlying": case.get("underlying"),
                    "day": case.get("day"),
                    "rows": len(times),
                    "outcome": "OK",
                }
            )

    summary = {
        "status": "PASS" if (confirmed == len(planned_requests) and not stopped_reason) else "FAIL",
        "confirmed": confirmed,
        "planned": len(planned_requests),
        "max_requests": max_requests,
        "stopped_reason": stopped_reason,
        "credential_fingerprint": creds.fingerprint(),
        "cases": case_summaries,
        "results": results,
    }
    redacted_report = {k: v for k, v in summary.items() if k != "results"}
    _write_reports(out_dir, redacted_report)
    return summary


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS index_1m (
            underlying VARCHAR NOT NULL,
            ts BIGINT NOT NULL,
            open DOUBLE NOT NULL,
            high DOUBLE NOT NULL,
            low DOUBLE NOT NULL,
            close DOUBLE NOT NULL,
            volume DOUBLE NOT NULL,
            open_interest DOUBLE NOT NULL,
            PRIMARY KEY (underlying, ts)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS opt_rolling_1m (
            underlying VARCHAR NOT NULL,
            expiry_flag VARCHAR NOT NULL,
            expiry_code INTEGER NOT NULL,
            rel_strike INTEGER NOT NULL,
            opt_type VARCHAR NOT NULL,
            ts BIGINT NOT NULL,
            open DOUBLE NOT NULL,
            high DOUBLE NOT NULL,
            low DOUBLE NOT NULL,
            close DOUBLE NOT NULL,
            volume DOUBLE NOT NULL,
            strike DOUBLE NOT NULL,
            spot DOUBLE NOT NULL,
            iv DOUBLE NOT NULL,
            oi DOUBLE NOT NULL,
            PRIMARY KEY (underlying, expiry_flag, expiry_code, rel_strike, opt_type, ts)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS download_log (
            endpoint VARCHAR NOT NULL,
            params_hash VARCHAR NOT NULL,
            rows INTEGER NOT NULL,
            recorded_at BIGINT NOT NULL,
            PRIMARY KEY (endpoint, params_hash)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS download_windows (
            window_start VARCHAR NOT NULL,
            window_end VARCHAR NOT NULL,
            underlying VARCHAR NOT NULL,
            strike_band INTEGER NOT NULL,
            status VARCHAR NOT NULL,
            requests_ok INTEGER NOT NULL,
            requests_total INTEGER NOT NULL,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY (window_start, window_end, underlying, strike_band)
        )
        """
    )


class OHLCConflictError(ValueError):
    """Raised when incoming bars conflict with existing OHLC values for the same key."""


def _ohlc_equal(left: tuple[float, float, float, float], right: tuple[float, float, float, float]) -> bool:
    return all(math.isclose(a, b, rel_tol=0.0, abs_tol=1e-9) for a, b in zip(left, right, strict=True))


def _check_ohlc_conflicts(
    key_desc: str,
    incoming: list[tuple[int, tuple[float, float, float, float]]],
    existing: dict[int, tuple[float, float, float, float]],
) -> None:
    seen: dict[int, tuple[float, float, float, float]] = {}
    for ts, ohlc in incoming:
        if ts in seen and not _ohlc_equal(seen[ts], ohlc):
            raise OHLCConflictError(
                f"Conflicting OHLC duplicate for {key_desc} ts={ts}: batch={seen[ts]}, incoming={ohlc}"
            )
        seen[ts] = ohlc
        if ts in existing and not _ohlc_equal(existing[ts], ohlc):
            raise OHLCConflictError(
                f"Conflicting OHLC duplicate for {key_desc} ts={ts}: existing={existing[ts]}, incoming={ohlc}"
            )


def _bulk_insert_ignore(
    con: duckdb.DuckDBPyConnection,
    table: str,
    columns: tuple[str, ...],
    records: list[tuple],
    *,
    chunk_size: int = 500,
) -> None:
    if not records:
        return
    col_sql = ", ".join(columns)
    row_ph = "(" + ", ".join("?" for _ in columns) + ")"
    for start in range(0, len(records), chunk_size):
        chunk = records[start : start + chunk_size]
        values_sql = ", ".join(row_ph for _ in chunk)
        flat = [value for row in chunk for value in row]
        con.execute(f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES {values_sql}", flat)


def _insert_results(con: duckdb.DuckDBPyConnection, results: list[dict]) -> None:
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    for item in results:
        case = item["case"]
        endpoint = item["endpoint"]
        params = item["params"]
        req_hash = item.get("params_hash") or _params_hash(endpoint, params)
        row = item["row"]
        times = _normalize_ts_list(row["timestamp"])

        if case["route"] == "intraday":
            ois = row.get("open_interest") or [0.0] * len(times)
            records = [
                (
                    case["underlying"],
                    ts,
                    float(row["open"][i]),
                    float(row["high"][i]),
                    float(row["low"][i]),
                    float(row["close"][i]),
                    float(row["volume"][i]),
                    float(ois[i]),
                )
                for i, ts in enumerate(times)
            ]
            if records:
                min_ts = min(r[1] for r in records)
                max_ts = max(r[1] for r in records)
                existing = {
                    int(r[0]): (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
                    for r in con.execute(
                        """
                        SELECT ts, open, high, low, close FROM index_1m
                        WHERE underlying = ? AND ts BETWEEN ? AND ?
                        """,
                        [case["underlying"], min_ts, max_ts],
                    ).fetchall()
                }
                _check_ohlc_conflicts(
                    f"index_1m {case['underlying']}",
                    [(r[1], (r[2], r[3], r[4], r[5])) for r in records],
                    existing,
                )
                _bulk_insert_ignore(
                    con,
                    "index_1m",
                    ("underlying", "ts", "open", "high", "low", "close", "volume", "open_interest"),
                    records,
                )
        elif case["route"] == "rollingoption":
            records = [
                (
                    case["underlying"],
                    case["expiry"],
                    int(case["code"]),
                    int(case["offset"]),
                    case["side"],
                    ts,
                    float(row["open"][i]),
                    float(row["high"][i]),
                    float(row["low"][i]),
                    float(row["close"][i]),
                    float(row["volume"][i]),
                    float(row["strike"][i]),
                    float(row["spot"][i]),
                    float(row["iv"][i]),
                    float(row["oi"][i]),
                )
                for i, ts in enumerate(times)
            ]
            if records:
                min_ts = min(r[5] for r in records)
                max_ts = max(r[5] for r in records)
                existing_rows = con.execute(
                    """
                    SELECT ts, open, high, low, close, strike FROM opt_rolling_1m
                    WHERE underlying = ? AND expiry_flag = ? AND expiry_code = ?
                      AND rel_strike = ? AND opt_type = ? AND ts BETWEEN ? AND ?
                    """,
                    [case["underlying"], case["expiry"], int(case["code"]), int(case["offset"]), case["side"], min_ts, max_ts],
                ).fetchall()
                existing = {
                    int(r[0]): (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
                    for r in existing_rows
                }
                existing_strikes = {int(r[0]): float(r[5]) for r in existing_rows}
                for r in records:
                    ts_val, strike_val = r[5], r[11]
                    if ts_val in existing_strikes and not math.isclose(existing_strikes[ts_val], strike_val, rel_tol=0.0, abs_tol=1e-9):
                        raise OHLCConflictError(
                            f"Conflicting strike duplicate for opt_rolling_1m {case['underlying']} "
                            f"{case['expiry']}#{case['code']} {case['offset']} {case['side']} ts={ts_val}: "
                            f"existing={existing_strikes[ts_val]}, incoming={strike_val}"
                        )
                _check_ohlc_conflicts(
                    f"opt_rolling_1m {case['underlying']} {case['expiry']}#{case['code']} {case['offset']} {case['side']}",
                    [(r[5], (r[6], r[7], r[8], r[9])) for r in records],
                    existing,
                )
                # Also reject cross-rel_strike OHLC conflicts for the same dated contract/timestamp.
                unique_strikes = sorted({r[11] for r in records})
                placeholders = ", ".join("?" for _ in unique_strikes)
                dated_existing = {
                    (float(r[0]), int(r[1])): (float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                    for r in con.execute(
                        f"""
                        SELECT strike, ts, open, high, low, close FROM opt_rolling_1m
                        WHERE underlying = ? AND expiry_flag = ? AND expiry_code = ?
                          AND opt_type = ? AND ts BETWEEN ? AND ? AND strike IN ({placeholders})
                        """,
                        [
                            case["underlying"], case["expiry"], int(case["code"]),
                            case["side"], min_ts, max_ts, *unique_strikes,
                        ],
                    ).fetchall()
                }
                for r in records:
                    key = (r[11], r[5])
                    ohlc = (r[6], r[7], r[8], r[9])
                    if key in dated_existing and not _ohlc_equal(dated_existing[key], ohlc):
                        raise OHLCConflictError(
                            f"Conflicting cross-offset OHLC duplicate for opt_rolling_1m "
                            f"{case['underlying']} {case['expiry']}#{case['code']} strike={r[11]} "
                            f"{case['side']} ts={r[5]}: existing={dated_existing[key]}, incoming={ohlc}"
                        )
                _bulk_insert_ignore(
                    con,
                    "opt_rolling_1m",
                    (
                        "underlying", "expiry_flag", "expiry_code", "rel_strike", "opt_type", "ts",
                        "open", "high", "low", "close", "volume", "strike", "spot", "iv", "oi",
                    ),
                    records,
                )
        else:
            raise ValueError(f"Unsupported route for DuckDB storage: {case['route']}")

        con.execute(
            """
            INSERT OR IGNORE INTO download_log (endpoint, params_hash, rows, recorded_at)
            VALUES (?, ?, ?, ?)
            """,
            (endpoint, req_hash, len(times), now_epoch),
        )


def store_raw_duckdb(db_path: Path | str, results: list[dict]) -> None:
    """Persist validated Dhan raw rows using UTC epoch integer timestamps under FileLock."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name("prism.lock")

    with FileLock(lock_path):
        with duckdb.connect(str(target)) as con:
            _ensure_tables(con)
            con.begin()
            try:
                _insert_results(con, results)
            except Exception:
                con.rollback()
                raise
            con.commit()
            con.execute("CHECKPOINT")


def plan_download_windows(
    start_date: str | date,
    end_date: str | date,
    *,
    window_days: int = 30,
) -> list[tuple[str, str]]:
    """Split inclusive ISO date range into contiguous windows of at most ``window_days`` days."""
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 1:
        raise ValueError(f"window_days must be a positive int, got {window_days!r}")
    start_dt = start_date if isinstance(start_date, date) else date.fromisoformat(str(start_date))
    end_dt = end_date if isinstance(end_date, date) else date.fromisoformat(str(end_date))
    if end_dt < start_dt:
        raise ValueError(f"end_date {end_dt} precedes start_date {start_dt}")
    windows: list[tuple[str, str]] = []
    cursor = start_dt
    while cursor <= end_dt:
        w_end = min(end_dt, cursor + timedelta(days=window_days - 1))
        windows.append((cursor.isoformat(), w_end.isoformat()))
        cursor = w_end + timedelta(days=1)
    return windows


def _window_cases(
    window_start: str,
    window_end: str,
    *,
    underlying: str,
    strike_band: int,
) -> list[dict]:
    from prism.core.reference import calendar

    cal = calendar.default_calendar()
    start_dt = date.fromisoformat(window_start)
    end_dt = date.fromisoformat(window_end)
    cases: list[dict] = [
        {
            # Dhan v2 /charts/intraday treats toDate inclusively (verified live).
            "route": "intraday",
            "day": window_start,
            "end": window_end,
            "underlying": underlying,
        }
    ]
    day = start_dt
    while day <= end_dt:
        if cal.session("NFO", day):
            d_iso = day.isoformat()
            for expiry_flag in ("WEEK", "MONTH"):
                for side in ("CE", "PE"):
                    for offset in range(-strike_band, strike_band + 1):
                        cases.append(
                            {
                                # Dhan v2 /charts/rollingoption treats toDate inclusively (verified live).
                                "route": "rollingoption",
                                "day": d_iso,
                                "end": d_iso,
                                "underlying": underlying,
                                "expiry": expiry_flag,
                                "code": 1,
                                "offset": offset,
                                "side": side,
                            }
                        )
        day += timedelta(days=1)
    return cases


def _validate_strike_band(band) -> int:
    if type(band) is not int or not 0 <= band <= 10:
        raise ValueError("strike_band must be an integer between 0 and 10")
    return band


def preview_history(db_path, start, end, band):
    """Count logical requests, excluding requests covered by saved checkpoints."""
    band = _validate_strike_band(band)
    windows = plan_download_windows(start, end)
    plan = [(first, last, _window_cases(first, last, underlying="NIFTY", strike_band=band))
            for first, last in windows]
    planned = sum(len(cases) for _, _, cases in plan)
    cached = set()
    completed = set()
    cache_checked = True
    if Path(db_path).is_file():
        try:
            with duckdb.connect(str(db_path), read_only=True) as db:
                tables = {row[0] for row in db.execute("SHOW TABLES").fetchall()}
                if "download_log" in tables:
                    cached = set(db.execute(
                        "SELECT endpoint, params_hash FROM download_log WHERE rows>0"
                    ).fetchall())
                if "download_windows" in tables:
                    completed = set(db.execute(
                        "SELECT window_start, window_end FROM download_windows "
                        "WHERE underlying='NIFTY' AND strike_band=? AND status='COMPLETE'", [band]
                    ).fetchall())
        except duckdb.IOException:
            # The running downloader can hold the database's writer lock.
            cache_checked = False
    pending = 0
    for first, last, cases in plan:
        if (first, last) not in completed:
            for case in cases:
                endpoint, params = dhan_manifest.request(case)
                pending += (endpoint, _params_hash(endpoint, params)) not in cached
    return {"windows": len(windows), "planned_requests": planned, "pending_requests": pending,
            "max_option_requests": planned - len(windows), "cache_checked": cache_checked}


def downloaded_coverage(db_path, start, end, band, *, research=None):
    """Count observed minute openings for requested series, independently of HTTP success."""
    import os
    from prism.core.reference import calendar

    band = _validate_strike_band(band)
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if research is None:
        research = os.getenv("PRISM_RESEARCH_EXCLUDE_SPECIAL") == "1"
    if research:
        from prism.data.contract_planner import expected_sessions

        expected = expected_sessions(first, last, research=True)
        sessions = [(day, grid.start, grid.stop) for day, grid in expected.items()]
        grids = dict.fromkeys(("NSE", "NFO"), sessions)
    else:
        cal = calendar.default_calendar()
        grids = {"NSE": [], "NFO": []}
        day = first
        while day <= last:
            for exchange, sessions in grids.items():
                hours = cal.session(exchange, day)
                if hours:
                    sessions.append((str(day), hours[0] // 10**9, hours[1] // 10**9))
            day += timedelta(days=1)

    total = missing = 0
    examples = []
    with duckdb.connect(str(db_path), read_only=True) as db:
        tables = {row[0] for row in db.execute("SHOW TABLES").fetchall()}
        for exchange, sessions in grids.items():
            if not sessions:
                continue
            option = exchange == "NFO"
            table = "opt_rolling_1m" if option else "index_1m"
            counts = {}
            if table in tables:
                columns = (
                    ", UPPER(TRIM(expiry_flag)) AS expiry_flag, rel_strike, "
                    "CASE UPPER(TRIM(opt_type)) WHEN 'CALL' THEN 'CE' WHEN 'PUT' THEN 'PE' "
                    "ELSE UPPER(TRIM(opt_type)) END AS opt_type"
                    if option else ""
                )
                flags = "AND expiry_code=1 AND abs(rel_strike)<=?" if option else ""
                values = ", ".join("(?, ?, ?)" for _ in sessions)
                args = [value for row in sessions for value in row]
                if option:
                    args.append(band)
                counts = {
                    tuple(row[:-1]): row[-1] for row in db.execute(
                        f"""WITH sessions(day, first_ts, stop_ts) AS (VALUES {values})
                        SELECT day {columns}, count(DISTINCT ts) FROM {table} JOIN sessions
                        ON ts>=first_ts AND ts<stop_ts AND (ts-first_ts)%60=0
                        WHERE underlying='NIFTY' AND {"volume>0" if option else "volume>=0"}
                        {flags} GROUP BY ALL""", args
                    ).fetchall()
                }
            series = [(flag, rel, side) for flag in ("WEEK", "MONTH")
                      for rel in range(-band, band + 1) for side in ("CE", "PE")] if option else [()]
            for day, s_first, s_last in sessions:
                expected_minutes = (s_last - s_first) // 60
                for key in series:
                    count = counts.get((day, *key), 0)
                    total += 1
                    if count < expected_minutes:
                        missing += 1
                        if len(examples) < 12:
                            examples.append({"day": day, "series": list(key) if key else ["spot"],
                                             "observed_minutes": count, "missing_minutes": expected_minutes - count})
    return {"series_checked": total, "series_with_minute_gaps": missing, "examples": examples}


def download_history(
    creds: DhanCreds,
    db_path: Path | str,
    start_date: str | date,
    end_date: str | date,
    *,
    strike_band: int = 10,
    underlying: str = "NIFTY",
    window_days: int = 30,
    max_retries: int = 2,
    min_spacing_s: float = MIN_SPACING_SECONDS,
    transport: httpx.BaseTransport | None = None,
    check_market_hours: bool = True,
    now_ist: datetime | None = None,
    allow_market_hours: bool = False,
    pause_fn=time_mod.sleep,
) -> dict:
    """Download 1m Spot and WEEK/MONTH rolling options in resumable 30-day windows.

    Defers daily candles. Resumes strictly by skipping windows recorded as COMPLETE.
    """
    if isinstance(strike_band, bool) or not isinstance(strike_band, int) or not (0 <= strike_band <= 10):
        raise ValueError(f"strike_band must be an int in 0..10, got {strike_band!r}")
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ValueError(f"max_retries must be a non-negative int, got {max_retries!r}")

    _check_market_hours(now_ist, allow_market_hours=allow_market_hours if check_market_hours else True)
    u_norm = str(underlying).strip().upper()
    windows = plan_download_windows(start_date, end_date, window_days=window_days)

    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name("prism.lock")

    windows_completed = 0
    windows_skipped = 0
    retries_used = 0
    requests_sent = 0
    stopped_reason: str | None = None

    with (
        FileLock(lock_path),
        duckdb.connect(str(target)) as con,
        httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=15.0,
        ) as client,
    ):
        _ensure_tables(con)

        for w_start, w_end in windows:
            existing = con.execute(
                """
                SELECT status FROM download_windows
                WHERE window_start = ? AND window_end = ? AND underlying = ? AND strike_band = ?
                """,
                [w_start, w_end, u_norm, strike_band],
            ).fetchone()
            if existing and existing[0] == "COMPLETE":
                windows_skipped += 1
                continue

            cases = _window_cases(w_start, w_end, underlying=u_norm, strike_band=strike_band)
            now_epoch = int(datetime.now(timezone.utc).timestamp())
            con.execute(
                """
                INSERT OR REPLACE INTO download_windows
                (window_start, window_end, underlying, strike_band, status, requests_ok, requests_total, updated_at)
                VALUES (?, ?, ?, ?, 'INCOMPLETE', 0, ?, ?)
                """,
                [w_start, w_end, u_norm, strike_band, len(cases), now_epoch],
            )
            con.execute("CHECKPOINT")

            requests_ok = 0
            window_failed = False
            for idx, case in enumerate(cases):
                endpoint, body = dhan_manifest.request(case)
                if endpoint not in ALLOWED_ENDPOINTS:
                    raise ValueError(f"Blocked non-historical endpoint: {endpoint}")
                req_hash = _params_hash(endpoint, body)
                already = con.execute(
                    "SELECT rows FROM download_log WHERE endpoint = ? AND params_hash = ?",
                    [endpoint, req_hash],
                ).fetchone()
                if already and int(already[0]) > 0:
                    requests_ok += 1
                    continue

                succeeded = False
                retry_delay_override: float | None = None
                for attempt in range(max_retries + 1):
                    if (requests_sent > 0 or attempt > 0) and min_spacing_s > 0:
                        wait_s = retry_delay_override if retry_delay_override is not None else min_spacing_s * (attempt + 1)
                        pause_fn(wait_s)
                    retry_delay_override = None
                    if attempt > 0:
                        retries_used += 1
                    requests_sent += 1
                    try:
                        response = client.post(
                            endpoint,
                            json=body,
                            headers={"access-token": creds.access_token},
                        )
                    except httpx.HTTPError as exc:
                        stopped_reason = f"transport error: {type(exc).__name__}"
                        continue

                    if response.status_code == 200:
                        try:
                            payload = response.json()
                        except ValueError as exc:
                            stopped_reason = f"schema mismatch: {type(exc).__name__}"
                            break
                        if isinstance(payload, dict) and (
                            str(payload.get("status", "")).lower() == "failure"
                            or payload.get("errorCode") is not None
                            or payload.get("code") is not None
                        ):
                            err_code, err_msg = _extract_error_info(response, creds)
                            mapped = map_dhan_error(err_code, fallback="HTTP 200 error payload")
                            stopped_reason = f"HTTP 200: {mapped}" + (f" [{err_msg}]" if err_msg else "")
                            if str(err_code or "").strip() in ("805", "RL001", "DH-904"):
                                continue
                            break
                        try:
                            is_rolling = case["route"] == "rollingoption"
                            row = payload["data"][case["side"].lower()] if is_rolling else payload
                            if row is None:
                                raise ValueError("rollingoption side payload is null")
                            # case["end"] is inclusive on Dhan v2; validate() expects exclusive upper bound.
                            dhan_manifest.validate(
                                row,
                                is_rolling,
                                expected_start=case["day"],
                                expected_end=(date.fromisoformat(case["end"]) + timedelta(days=1)).isoformat(),
                            )
                            _normalize_ts_list(row["timestamp"])
                        except (ValueError, KeyError, TypeError, AttributeError) as exc:
                            stopped_reason = f"schema mismatch: {type(exc).__name__} ({exc})"
                            break
                        con.begin()
                        try:
                            _insert_results(
                                con,
                                [{"case": case, "endpoint": endpoint, "params": body, "params_hash": req_hash, "row": row}],
                            )
                        except OHLCConflictError as exc:
                            con.rollback()
                            stopped_reason = str(exc)
                            break
                        except Exception:
                            con.rollback()
                            raise
                        con.commit()
                        requests_ok += 1
                        succeeded = True
                        stopped_reason = None
                        break

                    err_code, err_msg = _extract_error_info(response, creds)
                    mapped = map_dhan_error(err_code, fallback=f"HTTP {response.status_code}")
                    stopped_reason = f"HTTP {response.status_code}: {mapped}" + (f" [{err_msg}]" if err_msg else "")
                    if response.status_code not in (429, 500, 502, 503, 504):
                        break
                    raw_retry = response.headers.get("Retry-After")
                    if raw_retry:
                        try:
                            parsed_retry = float(raw_retry)
                            if math.isfinite(parsed_retry) and parsed_retry > 0:
                                retry_delay_override = min(parsed_retry, 60.0)
                        except ValueError:
                            pass

                if not succeeded:
                    window_failed = True
                    break

            now_epoch = int(datetime.now(timezone.utc).timestamp())
            final_status = "INCOMPLETE" if window_failed else "COMPLETE"
            con.execute(
                """
                INSERT OR REPLACE INTO download_windows
                (window_start, window_end, underlying, strike_band, status, requests_ok, requests_total, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [w_start, w_end, u_norm, strike_band, final_status, requests_ok, len(cases), now_epoch],
            )
            con.execute("CHECKPOINT")
            if window_failed:
                break
            windows_completed += 1

    return {
        "status": "COMPLETE" if stopped_reason is None else "INCOMPLETE",
        "windows_total": len(windows),
        "windows_completed": windows_completed,
        "windows_skipped": windows_skipped,
        "requests_sent": requests_sent,
        "retries_used": retries_used,
        "strike_band": strike_band,
        "stopped_reason": stopped_reason,
    }
