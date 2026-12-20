"""Measure the real OpenAlgo ORB path against the M4 limits on mock inputs."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from math import isfinite
from functools import partial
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


GRID = tuple((d, i / 20) for d in (0, 1) for i in range(1, 101))


def scores(table):
    rows = {}
    for row in table.itertuples():
        pair = (row.distance, row.reward)
        if (
            pair in rows
            or not isfinite(row.net_profit)
            or not isfinite(row.trades)
            or row.trades < 0
            or int(row.trades) != row.trades
        ):
            raise ValueError("Invalid sweep row")
        rows[pair] = (float(row.net_profit), int(row.trades))
    if rows.keys() != set(GRID):
        raise ValueError("Incomplete sweep")
    return [rows[p] for p in GRID]


def run_span(span, root, grid, *, native=False):
    expiry, days = span
    frame, meta = Archive(root / "archive").fetch("NIFTY", expiry, days, 42)
    if native:
        from .native_orb import native as execute

        rows, runs = execute(expiry, days, frame, GRID if grid else [(0, 2)])
        return len(frame), int(meta["cached"]), rows, os.getpid(), peak_bytes(), runs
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
        rows = scores(result.table)
    else:
        trades = bt.backtest(model, **args).trades
        rows = [(float(trades.net_pnl_rupees.sum()), len(trades))]
    return len(frame), int(meta["cached"]), rows, os.getpid(), peak_bytes()


def benchmark(root, full_grid=False, workers=1, native=False):
    full_grid = full_grid or native
    if not 1 <= workers <= 16:
        raise ValueError("Expected 1 to 16 workers")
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
    report.update(
        workers=workers,
        result_cache=False,
        engine="OpenAlgo native ORB" if native else "OpenAlgo public SDK",
    )
    peaks = {}
    for grid in [False, True]:
        minutes = hits = paths = 0
        totals = [[0.0, 0] for _ in range(200 if grid else 1)]
        start = perf_counter()
        run = partial(run_span, root=root, grid=grid)
        if native:
            run = partial(run, native=True)
        pool = ProcessPoolExecutor(workers) if workers > 1 else None
        try:
            # Bound outstanding work so the timed mode can stop early.
            chunk_size = len(spans) if full_grid or not grid else workers * 2
            for offset in range(0, len(spans), chunk_size):
                chunk = spans[offset : offset + chunk_size]
                results = pool.map(run, chunk) if pool else map(run, chunk)
                for count, (size, hit, rows, pid, rss, *extra) in enumerate(
                    results, offset + 1
                ):
                    peaks[pid] = max(peaks.get(pid, 0), rss)
                    paths += extra[0] if extra else len(rows)
                    hits += hit
                    minutes += size
                    for total, (profit, n) in zip(totals, rows, strict=True):
                        total[0] += profit
                        total[1] += n
                    if count % 20 == 0:
                        print(
                            f"{grid=} {count}/{len(spans)} {perf_counter() - start:.1f}s",
                            flush=True,
                        )
                    if grid and not full_grid and perf_counter() - start > 45:
                        break
                else:
                    continue
                break
        finally:
            if pool:
                pool.shutdown(cancel_futures=True)
        trades = sum(n for _, n in totals)
        if not grid:
            baseline = totals[0]
        elif count == len(spans):
            reference = totals[GRID.index((0, 2))]
            if reference[1] != baseline[1] or abs(reference[0] - baseline[0]) > 0.01:
                raise ValueError(
                    f"Optimizer disagrees with backtest: {reference} vs {baseline}"
                )
            report["settings"] = [
                dict(distance=d, reward=r, net_profit=round(profit, 2), trades=n)
                for (d, r), (profit, n) in zip(GRID, totals, strict=True)
            ]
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
            distinct_runs=paths,
        )
        print(json.dumps(report["sweep" if grid else "single"]), flush=True)
        report["peak_bytes"] = max(
            report.get("peak_bytes", 0),
            peak_bytes() + sum(v for k, v in peaks.items() if k != os.getpid()),
        )
        peaks.clear()
    report["memory_measure"] = "maximum phase sum of sampled process peaks"
    report["memory_passed"] = report["peak_bytes"] <= 4000000000
    publish(root, report, native)
    return report


def publish(root, report, native):
    # Historical totals are read only after both uncached runs finish.
    baseline = root / "benchmark-public.json"
    if native:
        report["public_parity"] = False
        if baseline.exists():
            original = json.loads(baseline.read_bytes())
            if (
                original.get("engine", "OpenAlgo public SDK") != "OpenAlgo public SDK"
                or any(
                    original.get(key) != report[key]
                    for key in ("market", "seed", "windows", "settings")
                )
                or any(
                    original[phase][k] != report[phase][k]
                    for phase in ("single", "sweep")
                    for k in ("minutes", "trades", "complete", "batches")
                )
            ):
                raise ValueError(
                    "Native benchmark differs from the public OpenAlgo report"
                )
            report["public_parity"] = True
            report["reference_created"] = original["created"]
    elif report["sweep"]["complete"]:
        save(baseline, report)
    save(root / "benchmark.json", report)


def save(path, report):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf8")
    tmp.replace(path)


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
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Independent expiry processes, 1 to 16 (default 1)",
    )
    parser.add_argument(
        "--native",
        action="store_true",
        help="Run the full mock ORB grid through the pinned OpenAlgo kernel and group identical orders",
    )
    opts = parser.parse_args()
    report = benchmark(opts.root, opts.full_grid, opts.workers, opts.native)
    print(json.dumps({k: v for k, v in report.items() if k != "settings"}))
