"""Optional DuckDB warehouse for inspecting the SDK's mock rolling and fixed series."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import duckdb
import pandas as pd

from .archive import Archive, windows, generate, validate


def build(root, options):
    validate(options)
    market, seed = options["market"], options["seed"]
    vault = Archive(root / "archive")
    path = vault.path.parent / f"{market}-{seed}.duckdb"
    batches = 0
    for year in range(options["first"], options["last"] + 1):
        for expiry, days in windows(year, market)[0].items():
            cached, meta = vault.fetch(market, expiry, days, seed)
            # Use the same writer reservation as the fixture cache.
            with closing(vault.connect()) as lock, lock:
                lock.execute("BEGIN IMMEDIATE")
                with duckdb.connect(
                    str(path), config={"threads": 2, "memory_limit": "256MB"}
                ) as db:
                    db.execute(
                        "create table if not exists batches(digest varchar primary key, minutes integer)"
                    )
                    if db.execute(
                        "select 1 from batches where digest=?", [meta["digest"]]
                    ).fetchone():
                        continue
                    captured = []
                    frame = generate(market, days, seed, expiry, capture=captured)
                    pd.testing.assert_frame_equal(frame, cached)
                    db.execute("begin")
                    db.register("spot", frame.iloc[:, :6])
                    db.execute(
                        "create table if not exists index_1m as select '' as underlying, * from spot limit 0"
                    )
                    db.execute("insert into index_1m select ?, * from spot", [market])
                    logs = []
                    streams = []
                    for endpoint, body, data in captured:
                        params = json.dumps(body, sort_keys=True)
                        logs.append(
                            (
                                market,
                                endpoint,
                                sha256(params.encode()).hexdigest(),
                                meta["digest"],
                            )
                        )
                        if endpoint.endswith("rollingoption"):
                            side = "CE" if body["drvOptionType"] == "CALL" else "PE"
                            stream = pd.DataFrame(data[side.lower()])
                            stream["timestamp"] = frame.timestamp
                            streams.append(
                                stream.assign(
                                    underlying=market,
                                    expiry_date=expiry,
                                    expiry_flag=body["expiryFlag"],
                                    expiry_code=body["expiryCode"],
                                    relative_strike=body["strike"],
                                    side=side,
                                    provenance="MOCK",
                                )
                            )
                    db.register("quotes", pd.concat(streams, ignore_index=True))
                    db.register(
                        "requests",
                        pd.DataFrame(
                            logs,
                            columns=[
                                "underlying",
                                "endpoint",
                                "parameter_hash",
                                "batch",
                            ],
                        ),
                    )
                    for name, relation in [
                        ("opt_rolling_1m", "quotes"),
                        ("download_log", "requests"),
                    ]:
                        db.execute(
                            f"create table if not exists {name} as from {relation} limit 0"
                        )
                        db.execute(f"insert into {name} from {relation}")
                    db.execute(
                        "create view if not exists opt_strike_1m as select underlying,timestamp,expiry_date,strike,side,open,provenance from opt_rolling_1m"
                    )
                    db.execute(
                        "insert into batches values (?,?)", [meta["digest"], len(frame)]
                    )
                    db.execute("commit")
                    batches += 1
    with duckdb.connect(str(path), read_only=True) as db:
        counts = {
            name: db.execute(f"select count(*) from {name}").fetchone()[0]
            for name in ("index_1m", "opt_rolling_1m", "opt_strike_1m", "download_log")
        }
    return dict(file=path.name, new_batches=batches, **counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(
            os.getenv("PRISM_DATA_DIR")
            or (
                "C:/trading/prism-data"
                if os.name == "nt"
                else Path.home() / ".prism-data"
            )
        ),
    )
    parser.add_argument("--market", choices=["NIFTY", "BANKNIFTY"], default="NIFTY")
    parser.add_argument("--first", type=int, default=2021)
    parser.add_argument("--last", type=int, default=2025)
    parser.add_argument("--seed", type=int, default=42)
    opts = vars(parser.parse_args())
    print(json.dumps(build(opts.pop("root"), opts)))
