"""Deterministic mock dataset. Prices have no market interpretation."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from ..core import Bar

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


def store(path: Path, frame=None):
    import duckdb

    import pandas as pd
    from ..history import LEGS, schedule, built_in

    if frame is None:
        frame = built_in().loc[lambda x: x.timestamp.str.startswith("2026-03-10")]
    times = pd.to_datetime(frame.timestamp).dt.tz_localize(IST)
    spot = frame.iloc[:, :6].copy()
    spot.columns = ["ts", "o", "h", "l", "c", "vix"]
    spot["ts"] = times
    expiry = pd.to_datetime(frame.timestamp.str[:10].map(schedule())).dt.date
    chain = pd.concat(
        [
            pd.DataFrame(
                dict(
                    ts=times,
                    expiry=expiry,
                    strike=k,
                    side=side,
                    price=frame[f"{k}{side}"],
                )
            )
            for k, side in LEGS
        ],
        ignore_index=True,
    )
    with duckdb.connect(str(path)) as db:
        db.execute("BEGIN")
        db.register("spot_frame", spot)
        db.register("chain_frame", chain)
        db.execute("CREATE OR REPLACE TABLE mock_spot AS SELECT * FROM spot_frame")
        db.execute("CREATE OR REPLACE TABLE mock_option AS SELECT * FROM chain_frame")
        db.execute("COMMIT")


def load(path):
    import duckdb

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
