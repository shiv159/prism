"""Read one local snapshot described by a JSON manifest. Epoch timestamps are absolute."""

import hashlib
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pandas as pd

from prism.data.contract_planner import (
    attach_verified_expiries,
    load_contract_terms,
    load_expiry_registry,
    _terms_key,
)

OHLC = ["open", "high", "low", "close"]
KEY = [
    "exchange",
    "instrument",
    "interval_s",
    "ts",
    "underlying",
    "expiry",
    "strike",
    "opt_type",
]
FIELDS = "file sha256 source_kind broker adapter_revision symbol security_id exchange instrument time_unit timezone bar_label interval_s retrieved_at revision".split()


def _load(file, meta):
    if file.suffix == ".csv":
        return pd.read_csv(file)
    if file.suffix == ".parquet":
        with duckdb.connect() as db:
            return db.execute("select * from read_parquet(?)", [str(file)]).df()
    if file.suffix == ".duckdb" and re.fullmatch(r"\w+", meta.get("table", "")):
        with duckdb.connect(
            str(file), read_only=True, config={"enable_external_access": False}
        ) as db:
            return db.execute(f'SELECT * FROM "{meta["table"]}"').df()
    raise ValueError("Expected CSV, Parquet or DuckDB with table")


def read_snapshot(path: Path) -> pd.DataFrame:
    meta = json.loads(path.read_text(encoding="utf-8"))
    for field in FIELDS:
        if field not in meta or (
            field not in ("broker", "security_id") and not meta[field]
        ):
            raise ValueError(f"Missing snapshot field {field}")
    ZoneInfo(meta["timezone"])
    if pd.Timestamp(meta["retrieved_at"]).tzinfo is None:
        raise ValueError("retrieved_at requires offset")
    unit, interval = meta["time_unit"], meta["interval_s"]
    if unit not in ("s", "ms", "us", "ns") or meta["bar_label"] not in (
        "open",
        "close",
    ):
        raise ValueError("Declare epoch unit and open/close label")
    if type(interval) is not int or interval <= 0:
        raise ValueError("Invalid interval")
    file = path.parent / meta["file"]
    if file.drive.startswith("\\\\") or not file.is_file():
        raise ValueError("Expected local snapshot")
    with file.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != meta["sha256"]:
            raise ValueError("Snapshot digest mismatch")
    df = _load(file, meta)
    if df.empty:
        raise ValueError("Empty snapshot")
    df["native_ts"] = df.ts
    scale = {"s": 1, "ms": 1000, "us": 10**6, "ns": 10**9}[unit]
    if df.ts.isna().any() or (pd.to_numeric(df.ts) % scale != 0).any():
        raise ValueError("Expected whole seconds")
    df["ts"] = pd.to_numeric(df.ts).astype("int64") // scale
    if meta["bar_label"] == "close":
        df["ts"] -= interval
    df["end_ts"] = df.ts + interval
    df["session_ist"] = (
        pd.to_datetime(df.ts, unit="s", utc=True)
        .dt.tz_convert("Asia/Kolkata")
        .dt.strftime("%Y-%m-%d")
    )
    for col in KEY[:3]:
        if col in df and not df[col].eq(meta[col]).all():
            raise ValueError(f"Inconsistent {col}")
        df[col] = meta[col]
    for col in ("oi", "volume", "revision", "available_at"):
        if col not in df:
            df[col] = meta.get(col, np.nan)
    df["revision"] = df.revision.astype("string").fillna(str(meta["revision"]))
    for field in ("volume", "oi"):
        df[field] = pd.to_numeric(df[field])
        values = df[field].dropna()
        if not np.isfinite(values).all() or (values < 0).any():
            raise ValueError(f"Invalid {field}")
    df[OHLC] = df[OHLC].apply(pd.to_numeric)
    if (
        not np.isfinite(df[OHLC]).all().all()
        or (df.low < 0).any()
        or (df.low != df[OHLC].min(axis=1)).any()
        or (df.high != df[OHLC].max(axis=1)).any()
    ):
        raise ValueError("Invalid OHLC")
    rolling = (
        "expiry_flag" in df or "expiry_code" in df or meta["source_kind"] == "rolling"
    )
    if rolling:
        df = attach_verified_expiries(
            df, load_expiry_registry(path.parent / meta["expiry_registry"])
        )
        terms = load_contract_terms(path.parent / meta["contract_terms"])
        for row in df.itertuples():
            if (
                _terms_key(
                    row.session_ist,
                    row.underlying,
                    row.expiry,
                    row.strike,
                    row.opt_type,
                )
                not in terms
            ):
                raise ValueError("Missing dated terms")
    if meta["exchange"] == "NFO" or set(KEY[5:]).intersection(df):
        if not set(KEY[4:]).issubset(df) or df[KEY[4:]].isna().any().any():
            raise ValueError("Missing option identity")
        df["expiry"] = pd.to_datetime(df.expiry, format="%Y-%m-%d").dt.strftime(
            "%Y-%m-%d"
        )
        df["strike"] = pd.to_numeric(df.strike)
        if (
            not df.opt_type.isin(["CE", "PE"]).all()
            or not (np.isfinite(df.strike) & (df.strike > 0)).all()
        ):
            raise ValueError("Invalid option")
        df["instrument"] = df.underlying
    else:
        if "underlying" in df and not df.underlying.eq(meta["instrument"]).all():
            raise ValueError("Mixed spot underlyings")
        df[KEY[4:]] = ["", "", 0, ""]
    df.attrs.update(
        {
            k: meta.get(k)
            for k in FIELDS[1:]
            + ["volume_basis", "volume_unit", "oi_unit", "tick_size"]
        }
    )
    return df
