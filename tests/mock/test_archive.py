from concurrent.futures import ThreadPoolExecutor
import json
from contextlib import closing
import random

import pandas as pd
import pytest
import openalgo.backtest as bt
from prism import archive, walk, dhan
from prism.app import Workspace
from test_app import call


def test_restart_and_integrity(tmp_path, monkeypatch):
    app = Workspace(tmp_path)
    options = dict(first=2023, last=2023, seed=12, market="NIFTY")
    groups = list(archive.windows(2023)[0].items())[:3]
    monkeypatch.setattr(archive, "windows", lambda *_: (dict(groups), []))
    original = archive.generate

    def interrupted(market, days, seed, expiry):
        if expiry == groups[1][0]:
            raise InterruptedError
        return original(market, days, seed, expiry)

    store = archive.Archive(tmp_path / "archive")
    with monkeypatch.context() as patch:
        patch.setattr(archive, "generate", interrupted)
        with pytest.raises(InterruptedError):
            store.prepare(options)
    status, body = call(app, "/archive", options)
    data = json.loads(body)
    assert status == 201 and data["reused"] == 1
    assert data["batches"][0]["expiry"] < data["batches"][1]["first"]
    assert store.prepare(options)["reused"] == 3
    assert call(app, "/archive", options | dict(token="x"))[0] == 400
    with closing(store.connect()) as db, db:
        db.execute("UPDATE batches SET payload=?", (b"invalid",))
    with pytest.raises(ValueError, match="digest"):
        store.prepare(options)


def test_serialize_and_missing_strike(tmp_path, monkeypatch):
    args = next(iter(archive.windows(2025, "BANKNIFTY")[0].items()))
    store = archive.Archive(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: store.fetch("BANKNIFTY", *args, 18), range(2))
        )
    assert sorted(x[1]["cached"] for x in results) == [False, True]
    pd.testing.assert_frame_equal(results[0][0], results[1][0])
    model, settings = walk.inputs("BANKNIFTY", *args, results[0][0])
    r = bt.backtest(model, **settings)
    assert len(r.trades) > 0 and r.trades.symbol.str.startswith("BANKNIFTY").all()
    original = dhan.MockHistory.post

    def missing(self, endpoint, body):
        result = original(self, endpoint, body)
        if body.get("strike") == "ATM":
            next(iter(result["data"].values()))["strike"][0] = 99900
        return result

    monkeypatch.setattr(dhan.MockHistory, "post", missing)
    with pytest.raises(ValueError):
        store.fetch("BANKNIFTY", *args, 19)
    with closing(store.connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1


def test_fifty_prefixes_and_warmup(tmp_path):
    expiry, days = next(iter(archive.windows(2025, "BANKNIFTY")[0].items()))
    frame = archive.Archive(tmp_path).fetch("BANKNIFTY", expiry, days, 42)[0]

    def execute(days, frame):
        model, params = walk.inputs("BANKNIFTY", expiry, days, frame)
        result = bt.backtest(model, **params)
        return result.fills[
            ["time", "symbol", "side", "quantity_units", "price_rupees"]
        ].reset_index(drop=True)

    full = execute(days, frame)
    assert len(days) > 11 and not full.empty
    warm = execute(days[-11:], frame.tail(3750 + 375))
    for fills in [warm]:
        pd.testing.assert_frame_equal(
            fills[fills.time >= days[-1]].reset_index(drop=True),
            full[full.time >= days[-1]].reset_index(drop=True),
        )
    single = frame.head(375)
    baseline = execute(days[:1], single)
    assert len(baseline) > 0
    for n in random.Random(42).sample(range(20, 375), 50):
        got = execute(days[:1], single.head(n))
        pd.testing.assert_frame_equal(
            got,
            baseline[baseline.time < days[0] + pd.Timedelta(minutes=n)].reset_index(
                drop=True
            ),
            check_dtype=False,
        )


def test_duckdb_provenance(tmp_path, monkeypatch):
    from prism import warehouse
    import duckdb

    batch = list(archive.windows(2024)[0].items())[:2]
    monkeypatch.setattr(warehouse, "windows", lambda *_: (dict(batch), []))
    options = dict(market="NIFTY", seed=5, first=2024, last=2024)
    counts = warehouse.build(tmp_path, options)
    assert counts["download_log"] == 32
    assert counts["opt_strike_1m"] == 14 * counts["index_1m"]
    assert warehouse.build(tmp_path, options)["new_batches"] == 0
    with duckdb.connect(
        str(tmp_path / "archive" / counts["file"]), read_only=True
    ) as db:
        assert db.execute(
            "select count(distinct expiry_date) from opt_strike_1m where provenance='MOCK'"
        ).fetchone() == (2,)
