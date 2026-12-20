"""Offline execution contract for the OpenAlgo benchmark and yearly folds."""

import json
import os
from zipfile import ZipFile

import pandas as pd
import pytest

from prism import benchmark as bench, walk


def test_sweep_exact_grid():
    frame = pd.DataFrame(bench.GRID, columns=["distance", "reward"])
    frame["net_profit"] = range(200)
    frame["trades"] = 3
    assert bench.scores(frame.iloc[::-1]) == [(i, 3) for i in range(200)]
    for bad in (
        frame.iloc[:-1],
        pd.concat([frame, frame.iloc[:1]]),
        frame.assign(reward=6),
        frame.assign(net_profit=float("inf")),
        frame.assign(trades=-1),
        frame.assign(trades=1.5),
    ):
        with pytest.raises(ValueError):
            bench.scores(bad)


def test_full_benchmark_report(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "windows", lambda year: ({year: [year]}, []))
    drift = 0

    def run(span, root, grid):
        rows = [(r + d + drift, 1) for d, r in bench.GRID] if grid else [(2, 1)]
        return 375, 1, rows, os.getpid(), 100

    monkeypatch.setattr(bench, "run_span", run)
    report = bench.benchmark(tmp_path, full_grid=True)
    assert report["sweep"]["trades"] == 1000
    assert report["settings"][39] == dict(distance=0, reward=2, net_profit=10, trades=5)
    assert len(report["settings"]) == 200
    drift = 1
    with pytest.raises(ValueError, match="disagrees"):
        bench.benchmark(tmp_path, full_grid=True)
    assert json.loads((tmp_path / "benchmark.json").read_text()) == report
    with pytest.raises(ValueError):
        bench.benchmark(tmp_path, workers=0)


def test_parallel_walk_matches_serial(tmp_path, monkeypatch):
    original = walk.windows

    def subset(year):
        groups, skipped = original(year)
        return dict(list(groups.items())[:2]), skipped

    monkeypatch.setattr(walk, "windows", subset)
    options = dict(first=2023, last=2024, mode="rolling", seed=42)

    def execute(workers):
        root = tmp_path / str(workers) / "walks"
        study = json.loads(walk.study(root, options, workers=workers))
        assert not any(b["reused_result"] for b in study["batches"])
        with ZipFile(root / study["id"] / "report.zip") as z:
            return [
                z.read(n) for n in ("sensitivity.csv", "folds.csv", "out-of-sample.csv")
            ]

    assert execute(1) == execute(2)


@pytest.mark.parametrize("expiry", ["2021-03-25", "2022-10-27", "2025-11-11"])
def test_native_late_entries_and_special_sessions(tmp_path, expiry):
    from datetime import date
    from prism.native_orb import native
    from prism.archive import Archive, windows

    end = date.fromisoformat(expiry)
    days = windows(end.year)[0][end]
    frame, _ = Archive(tmp_path).fetch("NIFTY", end, days, 42)
    pairs = [(0, 2), (1, 0.05), (1, 5), (0, 2)]
    rows, count = native(end, days, frame, pairs)
    assert count < len(pairs)
    model, args = walk.inputs("NIFTY", end, days, frame)
    for (distance, reward), (net, n) in zip(pairs, rows, strict=True):
        t = walk.bt.backtest(
            model, **args, params=dict(distance=distance, reward=reward)
        ).trades
        assert len(t) == n
        assert net == pytest.approx(t.net_pnl_rupees.sum(), abs=0.001)
        if expiry == "2021-03-25" and reward == 2:
            assert "13:55" in t.entry_time.dt.strftime("%H:%M").values


def test_native_cannot_overwrite_on_drift(tmp_path):
    info = dict(minutes=375, trades=2, complete=True, batches=1)
    report = dict(
        created="date",
        single=info,
        sweep=info,
        market="NIFTY",
        seed=42,
        windows=1,
        settings=[dict(net_profit=5)],
    )
    bench.publish(tmp_path, report, False)
    with pytest.raises(ValueError, match="differs"):
        bench.publish(tmp_path, report | dict(settings=[dict(net_profit=6)]), True)
    assert json.loads((tmp_path / "benchmark.json").read_text()) == report
    bench.publish(tmp_path, report.copy(), True)
    assert json.loads((tmp_path / "benchmark.json").read_text())["public_parity"]
