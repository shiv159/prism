"""Expiry-local OpenAlgo grids for synthetic dynamic NIFTY options."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import calendar, reference, costs
from .data import IST
from .core import Bar, Orb
from .history import LEGS
from .replay import strategy_inputs

GRID = [(offset, rr) for offset in (0, 1) for rr in (1, 2, 3)]


def windows(year):
    cal = calendar.Calendar()
    expiries = reference.default_tables().expiries(
        "NIFTY", "NFO", f"{year}-01-01", f"{year + 1}-01-31", cal
    )
    groups = defaultdict(list)
    skipped = []
    for row in cal.sessions("NFO", f"{year}-01-01", f"{year}-12-31").itertuples():
        start = pd.Timestamp(row.open, tz="UTC").tz_convert(IST)
        if (
            start.strftime("%H:%M") != "09:15"
            or row.close - row.open != 375 * 60 * 10**9
        ):
            skipped.append(str(row.date))
            continue
        groups[next(e for e in expiries if e >= row.date)].append(start)
    return groups, skipped


def sweep(expiry, days, seed):
    bars = []
    starts = {}
    for start in days:
        starts[start.date()] = len(bars)
        rng = np.random.default_rng([seed, start.toordinal()])
        times = pd.date_range(start, periods=375, freq="min")
        moves = rng.normal(0, rng.uniform(1, 3), 375)
        prices = 22000 + np.clip(np.rint(moves.cumsum()), -65, 65)
        vix = int(rng.integers(12, 27))
        for at, o, c in zip(times.to_pydatetime(), np.r_[22000, prices[:-1]], prices):
            bars.append(Bar(at, o, max(o, c) + 1, min(o, c) - 1, c, vix))
    frames = {}
    index = pd.DatetimeIndex([b.at for b in bars])
    spot = np.array([b.open for b in bars])
    for k, side in LEGS:
        name = reference.format_symbol("NIFTY", expiry, k, side)
        intrinsic = (spot - k) * (1 if side == "CE" else -1)
        premium = (
            np.round(
                (
                    80
                    + intrinsic * 0.5
                    + intrinsic**2 / 800
                    - np.tile(np.linspace(0, 5, 375), len(days))
                )
                * 20
            )
            / 20
        )
        frames[name] = pd.DataFrame(
            dict(open=premium, high=premium, low=premium, close=premium, volume=10000),
            index=index,
        )
    adapter, *_ = strategy_inputs(bars, frames, starts, dict.fromkeys(starts, expiry))

    class Dynamic(adapter(Orb("Dynamic"), 1)):
        distance = bt.param(0)
        reward = bt.param(2)

        def new_rule(self):
            return Orb("Dynamic", offset=self.distance, rr=self.reward)

    terms = {
        s: reference.default_tables().instrument(
            s, "NFO", days[-1].date(), calendar=calendar.Calendar()
        )
        for s in frames
    }
    return bt.optimize(
        Dynamic,
        instrument=terms,
        capital=100000,
        data=frames,
        workers=1,
        objective="net_profit",
        distance=[0, 1],
        reward=[1, 2, 3],
        slippage=bt.ticks(1),
        costs=costs.CostModel(brokerage=costs.flat(20)),
    )


def choose(history, mode):
    training = history[-1:] if mode == "rolling" else history
    return max(GRID, key=lambda pair: sum(row[pair] for row in training))


def study(root, options):
    if not isinstance(options, dict) or set(options) != {
        "first",
        "last",
        "seed",
        "mode",
    }:
        raise ValueError
    first, last, seed, mode = (options[k] for k in ("first", "last", "seed", "mode"))
    if (
        any(type(n) is not int for n in (first, last, seed))
        or not 2021 <= first < last <= 2025
        or not 0 <= seed <= 999
        or mode not in ("rolling", "expanding")
    ):
        raise ValueError
    key = uuid4().hex
    index = dict(options, id=key, created=datetime.now(timezone.utc).isoformat())
    history = []
    rows = []
    ledgers = []
    folds = []
    skipped = []
    for year in range(first, last + 1):
        winner = choose(history, mode) if history else None
        groups, excluded = windows(year)
        skipped.extend(excluded)
        total = dict.fromkeys(GRID, 0)
        counts = dict.fromkeys(GRID, 0)
        for expiry, days in groups.items():
            grid = sweep(expiry, days, seed)
            for row in grid.table.itertuples():
                pair = (row.distance, row.reward)
                total[pair] += round(row.net_profit * 100)
                counts[pair] += row.trades
                if pair == winner:
                    result = grid.select(distance=pair[0], reward=pair[1])
                    trades = result.trades
                    if (
                        len(trades) != row.trades
                        or abs(trades.net_pnl_rupees.sum() - row.net_profit) > 0.01
                    ):
                        raise RuntimeError("Optimizer and selected ledger disagree")
                    for t in trades.itertuples():
                        if (
                            t.entry_time.date() != t.exit_time.date()
                            or t.exit_time.date() > expiry
                            or t.entry_time.year != year
                        ):
                            raise RuntimeError("Unexpected holding period")
                    ledgers.append(
                        trades.assign(
                            distance=pair[0], reward=pair[1], expiry=str(expiry)
                        )
                    )
        history.append(total)
        for pair in GRID:
            rows.append(
                dict(
                    year=year,
                    distance=pair[0],
                    reward=pair[1],
                    net=total[pair] / 100,
                    trades=counts[pair],
                    selected=pair == winner,
                    sessions=sum(map(len, groups.values())),
                )
            )
        if winner:
            folds.append(
                dict(
                    train_from=first if mode == "expanding" else year - 1,
                    train_to=year - 1,
                    test=year,
                    distance=winner[0],
                    reward=winner[1],
                    net=total[winner] / 100,
                    baseline=total[0, 2] / 100,
                    trades=counts[winner],
                )
            )
    report = dict(
        index,
        folds=folds,
        grid=rows,
        skipped=skipped,
        oos=round(sum(f["net"] for f in folds), 2),
        source="Synthetic NIFTY ORB · one lot · INR 100000 per expiry window",
    )
    raw = json.dumps(report, allow_nan=False).encode()
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / key
        folder.mkdir()
        with ZipFile(folder / "report.zip", "w", ZIP_DEFLATED) as archive:
            archive.writestr("result.json", raw)
            archive.writestr("sensitivity.csv", pd.DataFrame(rows).to_csv(index=False))
            archive.writestr("folds.csv", pd.DataFrame(folds).to_csv(index=False))
            archive.writestr(
                "out-of-sample.csv", pd.concat(ledgers).to_csv(index=False)
            )
        (folder / "index.json").write_text(json.dumps(index), encoding="utf8")
        (folder / "result.json").write_bytes(raw)
        folder.rename(root / key)
    return raw
