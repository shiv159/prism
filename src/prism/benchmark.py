"""Measure the real OpenAlgo ORB path against the M4 limits on mock inputs."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import sys
from time import perf_counter
import os
import openalgo.backtest as bt
from .archive import Archive, windows
from .walk import inputs


def peak_bytes():
    if sys.platform == "win32":
        import ctypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("faults", ctypes.c_uint32),
                ("peak", ctypes.c_size_t),
                ("rest", ctypes.c_size_t * 7),
            ]

        info = Counters()
        info.cb = ctypes.sizeof(info)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(-1), ctypes.byref(info), info.cb
        ):
            raise OSError("Cannot read peak RSS")
        return info.peak
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
        1 if sys.platform == "darwin" else 1024
    )


def benchmark(root, full_grid=False):
    vault = Archive(root / "archive")
    spans = [
        (expiry, days)
        for year in range(2021, 2026)
        for expiry, days in windows(year)[0].items()
    ]
    report = dict(
        mode="MOCK",
        market="NIFTY",
        seed=42,
        platform=platform.platform(),
        python=platform.python_version(),
        cpu=platform.processor(),
        logical_cpus=os.cpu_count(),
        created=datetime.now(timezone.utc).isoformat(),
        windows=len(spans),
    )
    for grid in [False, True]:
        minutes = trades = hits = 0
        start = perf_counter()
        for count, (expiry, days) in enumerate(spans, 1):
            frame, meta = vault.fetch("NIFTY", expiry, days, 42)
            hits += int(meta["cached"])
            model, args = inputs("NIFTY", expiry, days, frame)
            if grid:
                result = bt.optimize(
                    model,
                    **args,
                    workers=1,
                    objective="net_profit",
                    distance=[0, 1],
                    reward=[i / 20 for i in range(1, 101)],
                )
                if len(result.table) != 200 or result.table.net_profit.isna().any():
                    raise ValueError("Incomplete sweep")
                trades += int(result.table.trades.sum())
            else:
                result = bt.backtest(model, **args)
                trades += len(result.trades)
            minutes += len(frame)
            if grid and not full_grid and perf_counter() - start > 45:
                break
        elapsed = perf_counter() - start
        target = 45 if grid else 5
        report["sweep" if grid else "single"] = dict(
            seconds=round(elapsed, 3),
            budget_seconds=target,
            passed=count == len(spans) and elapsed <= target,
            combinations=200 if grid else 1,
            minutes=minutes,
            trades=trades,
            complete=count == len(spans),
            batches=count,
            cached=hits,
        )
        print(json.dumps(report), flush=True)
    report["peak_bytes"] = peak_bytes()
    report["memory_passed"] = report["peak_bytes"] <= 4000000000
    path = root / "benchmark.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf8")
    tmp.replace(path)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full-grid",
        action="store_true",
        help="Continue the sweep even after exceeding 45 seconds.",
    )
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
    opts = parser.parse_args()
    print(json.dumps(benchmark(opts.root, opts.full_grid)))
