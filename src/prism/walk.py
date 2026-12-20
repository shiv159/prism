"""Expiry-local OpenAlgo grids for synthetic dynamic NIFTY options."""

from .archive import Archive, windows
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED


import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import calendar, reference, costs
from .data import IST
from .core import Bar, Orb
from .history import LEGS
from .replay import strategy_inputs

GRID = [(offset, rr) for offset in (0, 1) for rr in (1, 2, 3)]


def inputs(market, expiry, days, frame):
    scale = 2 if market == "BANKNIFTY" else 1
    index = pd.DatetimeIndex(pd.to_datetime(frame.timestamp)).tz_localize(IST)
    bars = [
        Bar(t, *values)
        for t, values in zip(
            index.to_pydatetime(), frame.iloc[:, 1:6].itertuples(index=False, name=None)
        )
    ]
    starts = {d.date(): 375 * i for i, d in enumerate(days)}
    frames = {}
    for k, side in LEGS:
        name = reference.format_symbol(market, expiry, k * scale, side)
        premium = frame[f"{k * scale}{side}"].to_numpy()
        frames[name] = pd.DataFrame(
            dict(open=premium, high=premium, low=premium, close=premium, volume=10000),
            index=index,
        )
    adapter, *_ = strategy_inputs(
        bars, frames, starts, dict.fromkeys(starts, expiry), market=market
    )

    class Dynamic(adapter(Orb("Dynamic"), 1)):
        distance = bt.param(0)
        reward = bt.param(2)

        def new_rule(self):
            return Orb("Dynamic", step=50 * scale, offset=self.distance, rr=self.reward)

    # Pin the dated fixture contract for every prefix, including calendar revisions.
    terms = {
        s: reference.default_tables().instrument(
            s, "NFO", expiry, calendar=calendar.Calendar()
        )
        for s in frames
    }
    if any(
        t.symbol != name or t.last_trading_day != expiry for name, t in terms.items()
    ):
        raise ValueError("Dated option contract mismatch")
    return Dynamic, dict(
        instrument=terms,
        capital=100000,
        data=frames,
        slippage=bt.ticks(1),
        costs=costs.CostModel(brokerage=costs.flat(20)),
    )


def choose(history, mode):
    training = history[-1:] if mode == "rolling" else history
    return max(GRID, key=lambda pair: sum(row[pair] for row in training))


def study(root, options):
    if not isinstance(options, dict):
        raise ValueError
    options = {"market": "NIFTY"} | options
    market = options["market"]
    if market not in ("NIFTY", "BANKNIFTY") or set(options) != {
        "market",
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
    archive = Archive(root.parent / "archive")
    batches = []
    history = []
    rows = []
    ledgers = []
    folds = []
    skipped = []
    for year in range(first, last + 1):
        winner = choose(history, mode) if history else None
        groups, excluded = windows(year) if market == "NIFTY" else windows(year, market)
        skipped.extend(excluded)
        total = dict.fromkeys(GRID, 0)
        counts = dict.fromkeys(GRID, 0)
        for expiry, days in groups.items():
            frame, batch = archive.fetch(market, expiry, days, seed)
            batches.append(batch)
            model, args = inputs(market, expiry, days, frame)
            grid = bt.optimize(
                model,
                **args,
                workers=1,
                objective="net_profit",
                distance=[0, 1],
                reward=[1, 2, 3],
            )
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
        batches=batches,
        source=f"Mock Dhan {market} ORB · one lot · INR 100000 per expiry window",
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
