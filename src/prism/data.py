"""Deterministic mock dataset. Prices have no market interpretation."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import duckdb
from .core import Bar

IST = timezone(timedelta(hours=5, minutes=30))


def sample():
    start = datetime(2026, 3, 10, 9, 15, tzinfo=IST)
    previous = 22000
    for minute in range(375):
        price = 22000
        if 15 <= minute < 30:
            price += 2 * (minute - 14)
        if 35 <= minute < 55:
            price -= 2 * (minute - 34)
        yield Bar(
            start + timedelta(minutes=minute),
            previous,
            max(previous, price) + 1,
            min(previous, price) - 1,
            price,
            16,
        )
        previous = price


def store(path: Path):
    with duckdb.connect(str(path)) as db:
        db.execute("BEGIN")
        db.execute("""CREATE TABLE IF NOT EXISTS mock_spot(
            ts TIMESTAMPTZ PRIMARY KEY, o DOUBLE,h DOUBLE,l DOUBLE,c DOUBLE,vix DOUBLE)""")
        db.execute("""CREATE TABLE IF NOT EXISTS mock_option(
            ts TIMESTAMPTZ, expiry DATE, strike INTEGER, side VARCHAR, price DOUBLE,
            PRIMARY KEY(ts,expiry,strike,side))""")
        db.executemany(
            "INSERT OR REPLACE INTO mock_spot VALUES (?,?,?,?,?,?)",
            [(b.at, b.open, b.high, b.low, b.close, b.vix) for b in sample()],
        )
        db.execute("""INSERT OR REPLACE INTO mock_option
            SELECT ts, DATE '2026-03-10', k, side, 100 + sign * (o-k)*0.5
            FROM mock_spot CROSS JOIN range(21900,22150,50) AS strikes(k)
            CROSS JOIN (VALUES ('CE',1),('PE',-1)) AS options(side,sign)""")
        db.execute("COMMIT")


def load(path):
    with duckdb.connect(str(path), read_only=True) as db:
        bars = tuple(
            Bar(ts.astimezone(IST), *fields)
            for ts, *fields in db.execute(
                "SELECT ts,o,h,l,c,vix FROM mock_spot ORDER BY ts"
            ).fetchall()
        )
        quotes = {
            (ts.astimezone(IST), expiry, k, side): price
            for ts, expiry, k, side, price in db.execute(
                "SELECT ts,expiry,strike,side,price FROM mock_option"
            ).fetchall()
        }
    return bars, quotes
