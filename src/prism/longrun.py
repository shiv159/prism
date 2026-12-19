"""Seeded synthetic futures bars. OpenAlgo owns contract terms, rolls and execution."""

import json
from datetime import date, datetime, timezone
from tempfile import TemporaryDirectory
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import calendar, costs, reference
from .native import Trend, metrics, records


class NiftySeries(Trend):
    symbol = None
    underlying = "NIFTY"
    interval = "15m"


class BankSeries(NiftySeries):
    underlying = "BANKNIFTY"


def generate(market, first, last, seed=42):
    cal = calendar.Calendar()
    dates = cal.sessions("NFO", f"{first - 1}-10-01", f"{last}-12-31")
    expiries = reference.default_tables().expiries(
        market, "NFO", f"{first - 1}-10-01", f"{last + 1}-02-28", cal, series="monthly"
    )
    minutes = 60000000000
    bank = market == "BANKNIFTY"
    frames = []
    for d in dates.itertuples():
        t = np.arange(d.open, d.close, minutes, dtype=np.int64)
        rng = np.random.default_rng([seed, int(bank), d.date.toordinal()])
        scale = 2 if bank else 1
        centre = (40000 if bank else 19000) + round(
            400 * scale * np.sin(d.date.toordinal() / 42)
        )
        moves = rng.normal(0, scale * (4 + 2 * np.sin(d.date.toordinal() / 18)), len(t))
        close = centre + np.rint(moves.cumsum())
        opening = np.r_[centre, close[:-1]]
        frames.append(
            pd.DataFrame(
                dict(
                    open=opening,
                    high=np.maximum(opening, close) + scale,
                    low=np.minimum(opening, close) - scale,
                    close=close,
                    volume=10000,
                ),
                index=pd.to_datetime(t, utc=True).tz_convert("Asia/Kolkata"),
            )
        )
    all_bars = pd.concat(frames)
    data = {}
    for i, expiry in enumerate(expiries):
        if expiry < date(first - 1, 11, 1):
            continue
        block = all_bars.loc[str(expiries[max(0, i - 2)]) : str(expiry)]
        if not block.empty:
            contract = block.copy()
            contract[["open", "high", "low", "close"]] += expiry.month * 2
            data[reference.format_symbol(market, expiry)] = contract
    return data


def settings(market, first, last, seed):
    return dict(
        data=generate(market, first, last, seed),
        start=f"{first}-01-01",
        end=f"{last}-12-31",
        capital=1000000,
        roll=1,
        costs=costs.CostModel(brokerage=costs.flat(20)),
        slippage=bt.ticks(1),
        entry_from="09:30",
        entry_until="14:45",
        square_off="15:05",
        max_trades_per_day=3,
        max_daily_loss=5000,
    )


def study(root, options):
    if not isinstance(options, dict) or set(options) != {
        "first",
        "last",
        "market",
        "seed",
    }:
        raise ValueError
    first, last, market, seed = (
        options[k] for k in ("first", "last", "market", "seed")
    )
    if (
        market not in ("NIFTY", "BANKNIFTY")
        or any(type(x) is not int for x in (first, last, seed))
        or not 2021 <= first <= last <= 2025
        or not 0 <= seed <= 999
    ):
        raise ValueError
    cls = NiftySeries if market == "NIFTY" else BankSeries
    args = settings(market, first, last, seed)
    table = reference.default_tables()
    cal = calendar.Calendar()
    instruments = {
        sym: table.instrument(
            sym,
            "NFO",
            df.index[-1].date(),
            reference_price=19000 if market == "NIFTY" else 40000,
            calendar=cal,
        )
        for sym, df in args["data"].items()
    }
    args["instrument"] = instruments
    key = uuid4().hex
    index = dict(options, id=key, created=datetime.now(timezone.utc).isoformat())
    report = dict(
        index,
        source="Synthetic minute bars · EMA 10/40 · 15m · one lot · roll 1",
        capital=args["capital"],
        scenarios=[],
    )
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / key
        folder.mkdir()
        with ZipFile(folder / "report.zip", "w", ZIP_DEFLATED) as archive:
            for name, fee, ticks, delay in [
                ("Baseline", 20, 1, 0),
                ("Friction", 40, 3, 0),
                ("Late start", 20, 1, 1),
                ("Combined", 40, 3, 1),
            ]:
                run = args | dict(
                    costs=costs.CostModel(brokerage=costs.flat(fee)),
                    slippage=bt.ticks(ticks),
                    entry_from="10:30" if delay else "09:30",
                )
                result = bt.backtest(cls, **run)
                trades = result.trades
                for trade in trades.itertuples():
                    spec = instruments[trade.symbol]
                    if (
                        trade.exit_time.date() > spec.last_trading_day
                        or trade.entry_units != spec.lot_size
                    ):
                        raise RuntimeError("Unexpected futures contract terms")
                archive.writestr(name + "-trades.csv", trades.to_csv(index=False))
                daily = result.equity.equity_rupees.groupby(
                    result.equity.index.normalize()
                ).last()
                archive.writestr(name + "-daily.csv", daily.to_csv())
                stats = metrics(result)
                if not delay and fee == 20:
                    baseline = stats["net_profit"]
                    report["years"] = []
                    opening = args["capital"]
                    for year, series in daily.groupby(daily.index.year):
                        subset = trades[trades.entry_time.dt.year == year]
                        report["years"].append(
                            dict(
                                year=int(year),
                                sessions=len(series),
                                trades=len(subset),
                                contracts=subset.symbol.nunique(),
                                net=round(float(series.iloc[-1]) - opening, 2),
                                end=float(series.iloc[-1]),
                            )
                        )
                        opening = float(series.iloc[-1])
                    mc = result.monte_carlo(
                        simulations=1000, seed=seed, resample="sessions"
                    )
                    report["bootstrap"] = records(
                        mc.percentiles[["final_return", "max_drawdown"]].reset_index()
                    )
                report["scenarios"].append(
                    dict(
                        stats,
                        name=name,
                        fee=fee,
                        ticks=ticks,
                        entry_from=run["entry_from"],
                        delta=round(stats["net_profit"] - baseline, 2),
                        warnings=list(result.warnings),
                        contracts=trades.symbol.nunique(),
                        first_trade=str(trades.entry_time.min()),
                    )
                )
                del result
            checks = bt.robustness(cls, **args, checks="quick")
            report["checks"] = records(checks.verdicts)
            archive.writestr("robustness.html", checks.tearsheet())
            raw = json.dumps(report, allow_nan=False).encode()
            archive.writestr("result.json", raw)
        (folder / "result.json").write_bytes(raw)
        (folder / "index.json").write_text(json.dumps(index), encoding="utf8")
        folder.rename(root / key)
    return raw
