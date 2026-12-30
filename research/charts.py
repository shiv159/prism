"""Bounded views of the observed contracts used by a backtest."""
from pathlib import Path

import duckdb

from research.data import digest, snapshot
from research.service import read, trade_rows


def candles(root: Path, folder: Path, index: int):
    rows = trade_rows(folder)
    if not 0 <= index < len(rows):
        raise ValueError("Unknown trade")
    trade = rows[index]
    spec = read(folder / "request.json")
    data = snapshot(root, spec["dataset"])["files"]
    entry, exit = (int(trade[name]) for name in ("entry_ts", "exit_ts"))
    from prism.core.decisions import ts_to_ist_date
    from prism.data.contract_planner import load_expiry_registry
    session = ts_to_ist_date(entry)
    expiry = trade["expiry"]
    side = (trade.get("opt_type") or trade["side"]).strip().upper()
    side = {"CALL": "CE", "PUT": "PE"}.get(side, side)

    def checked(name):
        path = root / "objects" / name
        if Path(name).name != name or digest(path) != path.stem:
            raise ValueError("Dataset file changed")
        return str(path)

    expiry_rows = load_expiry_registry(Path(checked(data["expiry"])))
    series = [(k[2], k[3]) for k, value in expiry_rows.items()
              if k[:2] == (session, "NIFTY") and value.verified_expiry == expiry
              and value.verification_status == "VERIFIED"]
    if not series:
        raise ValueError("Contract mapping is unavailable")
    start, stop = entry - 1800, exit + 1800
    result = {"entry_ts": entry, "exit_ts": exit, "spot": [], "option": []}
    with duckdb.connect() as db:
        for table, label in (("index_1m", "spot"), ("opt_rolling_1m", "option")):
            month_key = session[:7]
            if month_key not in data[table]:
                raise ValueError(f"Missing {table} partition for {month_key}")
            file = checked(data[table][month_key])
            filters = ["underlying='NIFTY'", "ts BETWEEN ? AND ?",
                       "timezone('Asia/Kolkata', to_timestamp(ts))::date=?"]
            args = [file, start, stop, session]
            if label == "option":
                filters += ["strike=?", """CASE upper(trim(opt_type))
                    WHEN 'CALL' THEN 'CE' WHEN 'PUT' THEN 'PE'
                    ELSE upper(trim(opt_type)) END=?""", "(" + " OR ".join(
                    ["(expiry_flag=? AND expiry_code=?)"] * len(series)) + ")"]
                args.extend((float(trade["strike"]), side, *(x for pair in series for x in pair)))
            query = "SELECT DISTINCT ts,open,high,low,close FROM read_parquet(?) WHERE "
            bars = db.execute(query + " AND ".join(filters) + " ORDER BY ts", args).fetchall()
            if len({bar[0] for bar in bars}) != len(bars):
                raise ValueError("Conflicting candles for selected trade")
            result[label] = [dict(zip(("ts", "open", "high", "low", "close"), bar, strict=True)) for bar in bars]
    return result
