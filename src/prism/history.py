"""Offline synthetic NIFTY catalog. All session dates and expiries come from OpenAlgo."""

import hashlib
import io
import re
from functools import lru_cache
from tempfile import TemporaryDirectory
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from openalgo.backtest import calendar, reference

from .data import IST, sample

STRIKES = range(21900, 22150, 50)
LEGS = [(k, s) for k in STRIKES for s in ("CE", "PE")]
COLUMNS = ["timestamp", "open", "high", "low", "close", "vix"] + [
    f"{k}{s}" for k, s in LEGS
]


@lru_cache
def schedule():
    cal = calendar.Calendar()
    table = reference.default_tables()
    expiries = table.expiries("NIFTY", "NFO", "2026-03-01", "2026-03-31", cal)
    dates = cal.sessions("NFO", "2026-03-02", "2026-03-24").date
    return {str(day): str(next(e for e in expiries if e >= day)) for day in dates}


@lru_cache
def built_in():
    rows = []
    for day in schedule():
        rng = np.random.default_rng(int(day[-2:]))
        base = pd.Timestamp(day + " 09:15", tz=IST)
        change = rng.normal(0, 1.3, 375) + np.sin(np.arange(375) / 22) * 0.5
        closes = 22000 + np.clip(np.rint(np.cumsum(change)), -65, 65)
        for i, b in enumerate(sample()):
            if day == "2026-03-10":
                o, h, low, c, v = b.open, b.high, b.low, b.close, b.vix
            else:
                o = closes[i - 1] if i else 22000
                c = closes[i]
                h, low = max(o, c) + 1, min(o, c) - 1
                v = 13 + int(day[-2:]) % 12
            prices = [100 + (o - k) * (0.5 if s == "CE" else -0.5) for k, s in LEGS]
            rows.append(
                [
                    (base + pd.Timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M"),
                    o,
                    h,
                    low,
                    c,
                    v,
                    *prices,
                ]
            )
    return pd.DataFrame(rows, columns=COLUMNS)


def validate_frame(frame, *, sessions=None, scale=1):
    columns = COLUMNS[:6] + [f"{k * scale}{s}" for k, s in LEGS]
    if list(frame.columns) != columns or not 1 <= len(frame) <= (
        6000 if sessions is None else 375 * len(sessions)
    ):
        raise ValueError("Use the sample column order and up to 6,000 rows.")
    if (
        not isinstance(frame.index, pd.RangeIndex)
        or not frame.timestamp.astype(str)
        .str.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}")
        .all()
    ):
        raise ValueError(
            "Use exactly the template columns and YYYY-MM-DD HH:MM in IST."
        )
    stamps = pd.to_datetime(frame.timestamp, format="%Y-%m-%d %H:%M", errors="coerce")
    if (
        stamps.isna().any()
        or stamps.duplicated().any()
        or not stamps.is_monotonic_increasing
    ):
        raise ValueError(
            "Minutes must be unique, ordered and formatted YYYY-MM-DD HH:MM in IST."
        )
    days = stamps.dt.strftime("%Y-%m-%d").unique().tolist()
    expected = (
        sessions
        if sessions is not None
        else [d for d in schedule() if days[0] <= d <= days[-1]]
    )
    if days != expected:
        raise ValueError("Use consecutive trading sessions from the mock calendar.")
    for i, day in enumerate(days):
        index = pd.date_range(day + " 09:15", periods=375, freq="min")
        if not index.equals(pd.DatetimeIndex(stamps.iloc[i * 375 : (i + 1) * 375])):
            raise ValueError(
                f"{day} needs all 375 minutes from 09:15 through 15:29 IST."
            )
    data = frame.iloc[:, 1:].apply(pd.to_numeric, errors="coerce").astype(float)
    if (
        not np.isfinite(data.values).all()
        or (data <= 0).any().any()
        or (data > 100000).any().any()
    ):
        raise ValueError("Prices and VIX must be finite positive numbers.")
    if (data.high < data[["open", "close"]].max(axis=1)).any() or (
        data.low > data[["open", "close"]].min(axis=1)
    ).any():
        raise ValueError("Spot OHLC is inconsistent.")
    if not data.close.between(21926 * scale, 22074 * scale).all():
        raise ValueError("Spot outside the fixture strike range.")
    prices = data.iloc[:, 5:].values
    if prices.min() <= 5 or not np.allclose(
        prices * 20, np.rint(prices * 20), rtol=0, atol=1e-7
    ):
        raise ValueError("Option quotes must exceed ₹5 and use ₹0.05 increments.")
    data.insert(0, "timestamp", stamps.dt.strftime("%Y-%m-%d %H:%M"))
    return data


def encode(frame, fmt):
    if fmt == "csv":
        return frame.to_csv(index=False, lineterminator="\n").encode()
    with TemporaryDirectory() as tmp, duckdb.connect() as db:
        path = Path(tmp) / "sample.parquet"
        db.from_df(frame).write_parquet(str(path))
        return path.read_bytes()


class Catalog:
    def __init__(self, root):
        self.root = root / "datasets"
        self.root.mkdir(parents=True, exist_ok=True)

    def read(self, key):
        if key == "sample":
            return built_in()
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{16}", key):
            raise ValueError("Invalid dataset.")
        path = self.root / (key + ".csv")
        if (
            not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest()[:16] != key
        ):
            raise ValueError("Dataset missing or changed.")
        return validate_frame(pd.read_csv(path))

    def add(self, raw, fmt):
        try:
            if fmt == "csv":
                frame = pd.read_csv(io.BytesIO(raw), nrows=6001)
            else:
                with (
                    TemporaryDirectory() as tmp,
                    duckdb.connect(
                        config={"memory_limit": "128MB", "threads": 1}
                    ) as db,
                ):
                    path = Path(tmp) / "fixture.parquet"
                    path.write_bytes(raw)
                    relation = db.read_parquet(str(path))
                    if relation.columns != COLUMNS or any(
                        str(t)
                        not in ("VARCHAR", "DOUBLE", "FLOAT", "INTEGER", "BIGINT")
                        for t in relation.types
                    ):
                        raise ValueError
                    frame = relation.limit(6001).df()
        except (duckdb.Error, ValueError, OverflowError):
            raise ValueError(
                "Cannot parse file. Use the downloaded mock template."
            ) from None
        data = encode(validate_frame(frame), "csv")
        key = hashlib.sha256(data).hexdigest()[:16]
        temp = self.root / (key + ".tmp")
        temp.write_bytes(data)
        temp.replace(self.root / (key + ".csv"))
        return key

    def list(self):
        result = []
        for key in ["sample"] + [p.stem for p in sorted(self.root.glob("*.csv"))]:
            frame = self.read(key)
            sessions = []
            for day, part in frame.groupby(frame.timestamp.str[:10]):
                sessions.append(
                    dict(
                        day=day,
                        expiry=schedule()[day],
                        rows=len(part),
                        open=float(part.open.iloc[0]),
                        high=float(part.high.max()),
                        low=float(part.low.min()),
                        close=float(part.close.iloc[-1]),
                        vix=float(part.vix.iloc[-1]),
                    )
                )
            result.append(dict(id=key, sessions=sessions))
        return result

    def select(self, key, start, end):
        if not isinstance(start, str) or not isinstance(end, str) or start > end:
            raise ValueError("Invalid range.")
        frame = self.read(key)
        days = frame.timestamp.str[:10]
        if start not in days.values or end not in days.values:
            raise ValueError("Select valid trading days.")
        return frame.loc[days.between(start, end)].copy()
