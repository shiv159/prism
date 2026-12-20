"""Expiry-local OpenAlgo grids for synthetic dynamic NIFTY options."""

from .archive import Archive, windows
from contextlib import closing, nullcontext
from concurrent.futures import Future, ProcessPoolExecutor
from multiprocessing import get_context
import os
from hashlib import sha256
from importlib.metadata import version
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
            s, "NFO", expiry, calendar=calendar.default_calendar()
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


def engine_key():
    key = sha256()
    for name in ("openalgo", "numpy", "pandas"):
        key.update(version(name).encode())
    for name in ("walk", "replay", "core", "strategies", "archive", "dhan", "history"):
        candidate = Path(__file__).with_name(name + ".py")
        if not candidate.is_file():
            legacy = Path(__file__).with_name(name) / "legacy.py"
            if legacy.is_file():
                candidate = legacy
        key.update(candidate.read_bytes())
    return key.hexdigest()


def evaluate(archive, market, expiry, days, seed, winner, engine, pool):
    # Check the original compressed bytes before trusting cached SDK results.
    frame, batch = archive.fetch(market, expiry, days, seed, metadata_only=True)
    key = json.dumps([engine, batch["digest"], winner])
    with closing(archive.connect()) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS studies (key TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        row = db.execute(
            "SELECT digest,payload FROM studies WHERE key=?", (key,)
        ).fetchone()
        batch["reused_result"] = bool(row)
        if row:
            checksum, raw = row
            if sha256((key + raw).encode()).hexdigest() != checksum:
                raise ValueError("Study checksum mismatch")
            return batch, json.loads(raw)
    args = (archive, market, expiry, days, seed, winner, frame, batch, key)
    if pool:
        return pool.submit(run_grid, *args)
    return run_grid(*args)


def run_grid(archive, market, expiry, days, seed, winner, frame, batch, key):
    if frame is None:
        frame, loaded = archive.fetch(market, expiry, days, seed)
        if loaded["digest"] != batch["digest"]:
            raise ValueError("Batch changed")
    model, args = inputs(market, expiry, days, frame)
    grid = bt.optimize(
        model,
        **args,
        workers=1,
        objective="net_profit",
        distance=[0, 1],
        reward=[1, 2, 3],
    )
    scores = []
    ledger = None
    for row in grid.table.itertuples():
        pair = (row.distance, row.reward)
        scores.append([*pair, round(row.net_profit * 100), row.trades])
        if pair == winner:
            trades = grid.select(distance=pair[0], reward=pair[1]).trades
            if (
                len(trades) != row.trades
                or abs(trades.net_pnl_rupees.sum() - row.net_profit) > 0.01
            ):
                raise RuntimeError("Optimizer and selected ledger disagree")
            for t in trades.itertuples():
                if (
                    t.entry_time.date() != t.exit_time.date()
                    or t.exit_time.date() > expiry
                    or t.entry_time.year != days[0].year
                ):
                    raise RuntimeError("Unexpected holding period")
            ledger = trades.assign(
                distance=pair[0], reward=pair[1], expiry=str(expiry)
            ).to_csv(index=False, lineterminator="\n")
    if sorted((s[0], s[1]) for s in scores) != GRID or winner and ledger is None:
        raise RuntimeError("Incomplete optimization grid")
    result = dict(scores=scores, ledger=ledger)
    raw = json.dumps(result, allow_nan=False)
    with closing(archive.connect()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO studies VALUES(?,?,?)",
            (key, sha256((key + raw).encode()).hexdigest(), raw),
        )
    return batch, result


def study(root, options, *, workers=None):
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
    engine = engine_key()
    history = []
    rows = []
    ledgers = []
    folds = []
    skipped = []
    if workers is None:
        workers = min(4, os.cpu_count() or 1)
    with (
        ProcessPoolExecutor(workers, mp_context=get_context("spawn"))
        if workers > 1
        else nullcontext()
    ) as pool:
        for year in range(first, last + 1):
            winner = choose(history, mode) if history else None
            groups, excluded = (
                windows(year) if market == "NIFTY" else windows(year, market)
            )
            skipped.extend(excluded)
            total = dict.fromkeys(GRID, 0)
            counts = dict.fromkeys(GRID, 0)
            # Only missing results start workers. Consume in calendar order before
            # selecting the next year's winner, regardless of completion order.
            pending = [
                evaluate(archive, market, expiry, days, seed, winner, engine, pool)
                for expiry, days in groups.items()
            ]
            for item in pending:
                batch, outcome = item.result() if isinstance(item, Future) else item
                batches.append(batch)
                for distance, reward, net, trades in outcome["scores"]:
                    total[distance, reward] += net
                    counts[distance, reward] += trades
                if winner:
                    ledger = outcome["ledger"]
                    ledgers.append(ledger.partition("\n")[2] if ledgers else ledger)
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
        engine_digest=engine,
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
            archive.writestr("out-of-sample.csv", "".join(ledgers))
        (folder / "index.json").write_text(json.dumps(index), encoding="utf8")
        (folder / "result.json").write_bytes(raw)
        folder.rename(root / key)
    return raw
