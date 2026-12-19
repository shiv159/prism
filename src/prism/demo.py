"""Run with python -m src.prism.demo from the repository root."""

import json
import os
from pathlib import Path
import duckdb
import pandas as pd
from .core import Orb
from .shadow import shadow_trace
from .restore import drill
from .data import store, load
from .replay import replay


def run(
    directory,
    *,
    strategy="both",
    capital=20000,
    lots=1,
    rr=2,
    slip=0.05,
    profile=None,
    frame=None,
    selection=None,
    loss=0,
    limit=0,
):
    folder = directory / "mock"
    folder.mkdir(parents=True, exist_ok=True)
    db = folder / "fixture.duckdb"
    store(db, frame)
    strategies = [
        Orb(name, offset=i, rr=rr, filters=profile["filters"] if profile else None)
        for i, name in enumerate(("atm", "otm"))
        if strategy in (name, "both")
    ]
    result = replay(
        *load(db),
        strategies,
        capital=capital,
        lots=lots,
        slip=slip,
        loss=loss,
        limit=limit,
    )
    result["summary"].update(
        strategy=strategy, lots=lots, rr=rr, slip=slip, loss=loss, limit=limit
    )
    result["summary"]["sessions"] = len(result["daily"])
    if selection:
        result["summary"].update(selection)
    if profile:
        result["summary"]["profile"] = profile
    with duckdb.connect() as con:
        for name in ("trades", "equity"):
            frame = pd.DataFrame(result[name])
            if frame.empty:
                frame = pd.DataFrame(
                    columns="strategy entry exit side strike qty buy sell reason gross".split()
                )
            con.from_df(frame).write_parquet(str(folder / (name + ".parquet")))
    summary = json.dumps(result["summary"], sort_keys=True, indent=2)
    (folder / "summary.json").write_text(summary, encoding="utf8")
    (folder / "report.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>PRISM mock session</title>'
        "<h1>PRISM mock session</h1><p>Synthetic prices. Gate 1 HOLD.</p><pre>"
        + summary
        + "</pre>"
        + pd.DataFrame.from_dict(result["portfolio"], orient="index").to_html()
        + pd.DataFrame(result["daily"]).to_html(index=False)
        + pd.DataFrame(result["trades"]).to_html(index=False),
        encoding="utf8",
    )
    trace = shadow_trace(result["decisions"])
    (folder / "shadow.json").write_text(json.dumps(trace, indent=2), encoding="utf8")
    if drill(folder) != 375 * len(result["daily"]):
        raise ValueError("incomplete restored session")
    return result


if __name__ == "__main__":
    directory = os.getenv("PRISM_DATA_DIR") or (
        "C:/trading/prism-data" if os.name == "nt" else Path.home() / ".prism-data"
    )
    print(json.dumps(run(Path(directory))["summary"]))
