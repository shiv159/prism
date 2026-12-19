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


def run(directory):
    folder = directory / "mock"
    folder.mkdir(parents=True, exist_ok=True)
    db = folder / "fixture.duckdb"
    store(db)
    result = replay(*load(db), [Orb("atm"), Orb("otm", offset=1)])
    with duckdb.connect() as con:
        for name in ("trades", "equity"):
            frame = pd.DataFrame(result[name])
            con.from_df(frame).write_parquet(str(folder / (name + ".parquet")))
    summary = json.dumps(result["summary"], sort_keys=True, indent=2)
    (folder / "summary.json").write_text(summary, encoding="utf8")
    (folder / "report.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>PRISM mock session</title>'
        "<h1>PRISM mock session</h1><p>Synthetic prices. Gate 1 HOLD.</p><pre>"
        + summary
        + "</pre>"
        + pd.DataFrame(result["trades"]).to_html(index=False),
        encoding="utf8",
    )
    trace = shadow_trace(result["decisions"])
    (folder / "shadow.json").write_text(json.dumps(trace, indent=2), encoding="utf8")
    if drill(folder) != 375:
        raise ValueError("incomplete restored session")
    return result


if __name__ == "__main__":
    directory = os.getenv("PRISM_DATA_DIR") or (
        "C:/trading/prism-data" if os.name == "nt" else Path.home() / ".prism-data"
    )
    print(json.dumps(run(Path(directory))["summary"]))
