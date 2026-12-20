"""Resumable synthetic Dhan imports, partitioned by SDK expiry and calendar year."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
import zlib
import numpy as np
import pandas as pd
from openalgo.backtest import calendar, reference
from .data import IST
from .history import validate_frame


def windows(year, market="NIFTY"):
    cal = calendar.Calendar()
    expiries = reference.default_tables().expiries(
        market, "NFO", f"{year}-01-01", f"{year + 1}-01-31", cal
    )
    groups = defaultdict(list)
    skipped = []
    for row in cal.sessions("NFO", f"{year}-01-01", f"{year}-12-31").itertuples():
        start = pd.Timestamp(row.open, tz="UTC").tz_convert(IST)
        if (
            start.strftime("%H:%M") != "09:15"
            or row.close - row.open != 375 * 60 * 10**9
        ):
            skipped.append(str(row.date))
            continue
        groups[next(e for e in expiries if e >= row.date)].append(start)
    return groups, skipped


def generate(market, days, seed, expiry, capture=None):
    scale = 2 if market == "BANKNIFTY" else 1
    rows = []
    for start in days:
        rng = np.random.default_rng([seed, start.toordinal()])
        times = pd.date_range(start, periods=375, freq="min")
        moves = rng.normal(0, rng.uniform(1, 3), 375)
        prices = 22000 + np.clip(np.rint(moves.cumsum()), -65, 65)
        opening = np.r_[22000, prices[:-1]]
        rows.append(
            pd.DataFrame(
                dict(
                    timestamp=times.tz_localize(None),
                    open=opening * scale,
                    high=(np.maximum(opening, prices) + 1) * scale,
                    low=(np.minimum(opening, prices) - 1) * scale,
                    close=prices * scale,
                    vix=int(rng.integers(12, 27)),
                )
            )
        )
    sessions = [str(d.date()) for d in days]
    from . import dhan

    client = dhan.MockHistory(
        sessions[0], sessions[-1], pd.concat(rows, ignore_index=True), scale
    )
    if capture is not None:
        original = client.post

        def collect(endpoint, body):
            response = original(endpoint, body)
            capture.append((endpoint, body, response["data"]))
            return response

        client.post = collect
    monthly = reference.default_tables().expiries(
        market,
        "NFO",
        str(expiry.replace(day=1)),
        str(expiry),
        calendar.Calendar(),
        series="monthly",
    )
    return dhan.reconstruct(
        client,
        sessions[0],
        sessions[-1],
        sessions,
        "MONTH" if expiry in monthly else "WEEK",
    )


def validate(options):
    if not isinstance(options, dict) or set(options) != {
        "market",
        "first",
        "last",
        "seed",
    }:
        raise ValueError
    if (
        options["market"] not in ("NIFTY", "BANKNIFTY")
        or any(type(options[k]) is not int for k in ("seed", "first", "last"))
        or not 0 <= options["seed"] <= 999
        or not 2021 <= options["first"] <= options["last"] <= 2025
    ):
        raise ValueError


class Archive:
    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "fixtures-v1.sqlite"
        with closing(self.connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS batches (key TEXT PRIMARY KEY, digest TEXT NOT NULL, payload BLOB NOT NULL)"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def fetch(self, market, expiry, days, seed, *, metadata_only=False):
        sessions = [str(d.date()) for d in days]
        key = json.dumps([market, seed, str(expiry), sessions])
        # Serialize check + creation between processes. Roll back only the interrupted batch.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT digest,payload FROM batches WHERE key=?", (key,)
            ).fetchone()
            if row:
                digest, blob = row
                if sha256(key.encode() + blob).hexdigest() != digest:
                    raise ValueError("Invalid archive digest")
            else:
                frame = generate(market, days, seed, expiry)
                blob = zlib.compress(frame.to_csv(index=False).encode(), 1)
                digest = sha256(key.encode() + blob).hexdigest()
                db.execute("INSERT INTO batches VALUES (?,?,?)", (key, digest, blob))
        # Release the SQLite write lock before decoding and validating independent windows.
        if row:
            frame = (
                None if metadata_only else pd.read_csv(BytesIO(zlib.decompress(blob)))
            )
            if frame is not None:
                frame = validate_frame(
                    frame, sessions=sessions, scale=1 if market == "NIFTY" else 2
                )
        return frame, dict(
            expiry=str(expiry),
            first=sessions[0],
            last=sessions[-1],
            sessions=len(days),
            minutes=375 * len(days),
            digest=digest,
            cached=bool(row),
        )

    def prepare(self, options):
        validate(options)
        batches = []
        skipped = []
        for year in range(options["first"], options["last"] + 1):
            groups, excluded = windows(year, options["market"])
            skipped.extend(excluded)
            for expiry, days in groups.items():
                _, meta = self.fetch(options["market"], expiry, days, options["seed"])
                batches.append(meta)
        return dict(
            options,
            batches=batches,
            skipped=skipped,
            minutes=sum(b["minutes"] for b in batches),
            reused=sum(b["cached"] for b in batches),
        )
