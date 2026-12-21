"""Offline March 2026 NIFTY inventory. No client, credentials or download mode."""
import argparse
import csv
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
from openalgo.backtest import calendar, reference

IST = timezone(timedelta(hours=5, minutes=30))
FIRST = date(2026, 3, 1)
LAST = date(2026, 3, 31)


def sessions():
    cal = calendar.default_calendar()
    tables = reference.default_tables()
    expiries = sorted(tables.expiries("NIFTY", "NFO", FIRST.isoformat(), LAST.isoformat(), cal))
    for i in range(31):
        day = FIRST + timedelta(days=i)
        nfo = cal.session("NFO", day)
        if nfo != cal.session("NSE", day):
            raise ValueError(f"Check differing NSE/NFO grids on {day}")
        if nfo:
            expiry = next(e for e in expiries if e >= day)
            lot = tables.lot_size("NIFTY", "NFO", day, expiry)
            yield day, range(*(n // 10**9 for n in nfo), 60), expiry, lot


def cache(connection):
    """Count valid observations by timestamp without exporting prices."""
    start = int(datetime(2026, 3, 1, tzinfo=IST).timestamp())
    end = int(datetime(2026, 4, 1, tzinfo=IST).timestamp())
    result = {}
    for table, extra in (
        ("index_1m", "NULL, NULL, NULL, NULL, TRUE"),
        ("opt_rolling_1m", "expiry_flag, expiry_code, rel_strike, opt_type, "
         "isfinite(strike) AND strike > 0 AND isfinite(spot) AND spot > 0"),
    ):
        rows = connection.execute(f"""
            SELECT ts, {extra},
                   isfinite(open) AND isfinite(high) AND isfinite(low) AND isfinite(close)
                   AND low > 0 AND low <= least(open, close) AND high >= greatest(open, close)
                   AND isfinite(volume) AND volume >= 0
            FROM {table} WHERE underlying = 'NIFTY' AND ts >= ? AND ts < ?
        """, [start, end])
        for ts, flag, code, offset, side, contract_ok, prices_ok in rows.fetchall():
            day = datetime.fromtimestamp(ts, IST).date()
            key = (day, flag, code, offset, side)
            seen, valid = result.setdefault(key, (Counter(), set()))
            seen[ts] += 1
            if contract_ok and prices_ok:
                valid.add(ts)
    return result


def inventory(connection):
    stored = cache(connection)
    for day, grid, expiry, lot in sessions():
        expected = set(grid)
        targets = [("spot", None, None, None, None), ("clock", None, None, None, None)]
        targets.extend(("option", "WEEK", 1, offset, side)
                       for offset in range(-10, 11) for side in ("CE", "PE"))
        for kind, flag, code, offset, side in targets:
            seen, valid = Counter(), set()
            if kind != "clock":
                seen, valid = stored.pop((day, flag, code, offset, side), (seen, valid))
            usable = {ts for ts in valid if ts in expected and seen[ts] == 1}
            gaps = sorted(expected - usable)
            if kind == "clock":
                state = "unresolved_source"
            elif seen.total() != len(usable):
                state = "review"
            elif not gaps:
                state = "cached"
            else:
                state = "partial" if usable else "missing"
            yield dict(
                session_ist=day.isoformat(), series=kind, underlying="NIFTY",
                expiry_flag=flag, expiry_code=code, offset=offset, side=side,
                candidate_expiry=expiry.isoformat() if flag else None,
                candidate_lot=lot if flag else None,
                expected=len(expected), cached=seen.total(), usable=len(usable),
                missing=len(gaps), first_gap_ist=datetime.fromtimestamp(gaps[0], IST).strftime("%H:%M") if gaps else "",
                state=state,
            )
    if stored:
        raise ValueError(f"Review out-of-scope cached series before planning: {list(stored)[:5]}")


def manifest(rows):
    """One planning slot per incomplete series-day. No executable HTTP payloads."""
    for row in rows:
        if row["state"] not in ("missing", "partial"):
            continue
        option = row["series"] == "option"
        offset = row["offset"]
        yield dict(
            **row, endpoint="rollingoption" if option else "intraday",
            security_id="13", interval_minutes=1,
            strike=("ATM" + (f"{offset:+d}" if offset else "")) if option else "",
            option_type={"CE": "CALL", "PE": "PUT"}.get(row["side"], ""),
            status="HOLD_VERIFY_EXPIRY_AND_WINDOW" if option else "HOLD_VERIFY_WINDOW",
        )


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path, help="New directory for planning CSVs")
    args = parser.parse_args()
    with duckdb.connect(str(args.database.resolve(strict=True)), read_only=True) as connection:
        rows = list(inventory(connection))
    requests = list(manifest(rows))
    args.output.mkdir(parents=True, exist_ok=False)
    columns = list(rows[0])
    write_csv(args.output / "march-cache-inventory.csv", rows, columns)
    write_csv(args.output / "march-dry-run.csv", requests, columns + [
        "endpoint", "security_id", "interval_minutes", "strike", "option_type", "status"])
    print(Counter((r["series"], r["state"]) for r in rows))
    print("HOLD. Planning slots only:", Counter(r["endpoint"] for r in requests))


if __name__ == "__main__":
    main()
