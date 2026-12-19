"""Native OpenAlgo futures research using only generated minute bars."""

import json
from zipfile import ZipFile, ZIP_DEFLATED
import numpy as np
import pandas as pd
import openalgo.backtest as bt
from openalgo import ta
from .strategies import FUTURES
from openalgo.backtest import calendar, costs


class Trend(bt.Strategy):
    max_adds = 0
    symbol = "NIFTY30MAR26FUT"
    exchange = "NFO"
    interval = "1m"
    fast = bt.param(10)
    slow = bt.param(40)
    contracts = bt.param(1)

    rsi_min = bt.param(0)
    rsi_max = bt.param(100)
    atr_min = bt.param(0)
    trend = bt.param(0)
    cutoff = bt.param(0)

    def init(self):
        if self.rsi_min or self.rsi_max < 100:
            self.strength = self.I(ta.rsi, self.close, 14)
        if self.atr_min:
            self.volatility = self.I(ta.atr, self.high, self.low, self.close, 14)
        if self.trend:
            self.bias = self.I(ta.ema, self.close, self.trend)

        self.quick = self.I(ta.ema, self.close, self.fast)
        self.base = self.I(ta.ema, self.close, self.slow)

    def on_bar(self, bar):
        if self.orders:
            return
        if self.cutoff and self.now.hour * 60 + self.now.minute >= self.cutoff:
            if not self.position.is_flat:
                self.exit(reason="manual")
            return
        if self.position.is_flat and self.quick.crossed_above(self.base):
            if (
                self.rsi_min or self.rsi_max < 100
            ) and not self.rsi_min <= self.strength[-1] <= self.rsi_max:
                return
            if self.atr_min and not self.volatility[-1] >= self.atr_min:
                return
            if self.trend and not self.close[-1] > self.bias[-1]:
                return
            self.buy(lots=self.contracts)
        elif self.position.is_long and self.quick.crossed_below(self.base):
            self.exit()


class BankTrend(Trend):
    symbol = "BANKNIFTY30MAR26FUT"


def fixture(symbol, days):
    bank = symbol.startswith("BANK")
    sessions = (
        calendar.Calendar().sessions("NFO", "2026-02-12", "2026-03-24").tail(days + 8)
    )
    rng = np.random.default_rng(43 if bank else 42)
    frames = []
    price = 50000 if bank else 22000
    for start in sessions.open:
        times = pd.date_range(
            pd.Timestamp(start, tz="Asia/Kolkata"), periods=375, freq="min"
        )
        moves = rng.normal(0, 6, 375) + np.sin(
            np.arange(375) / 22 + rng.uniform(0, 6)
        ) * rng.uniform(0, 4)
        close = price + np.cumsum(np.rint(moves)) * (2 if bank else 1)
        opening = np.r_[price, close[:-1]]
        frames.append(
            pd.DataFrame(
                dict(
                    open=opening,
                    high=np.maximum(opening, close) + 2,
                    low=np.minimum(opening, close) - 2,
                    close=close,
                    volume=10000,
                ),
                index=times,
            )
        )
        price = close[-1]
    return pd.concat(frames)


MODELS = {"NIFTY": Trend, "BANKNIFTY": BankTrend}
DEFAULTS = dict(
    market="NIFTY",
    capital=1000000,
    fast=10,
    slow=40,
    lots=1,
    loss=5000,
    limit=3,
    study=False,
)


def validate(options):
    if not isinstance(options, dict) or options.keys() != DEFAULTS.keys():
        raise ValueError("invalid request")
    if options["market"] not in (*MODELS, "both") or type(options["study"]) is not bool:
        raise ValueError("unknown market")
    if options["market"] == "both" and options["study"]:
        raise ValueError("single strategy required for optimization")
    for key, low, high in [
        ("capital", 500000, 10000000),
        ("fast", 4, 18),
        ("slow", 25, 60),
        ("lots", 1, 3),
        ("loss", 1000, 100000),
        ("limit", 1, 8),
    ]:
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError("invalid " + key)
    if options["capital"] < options["lots"] * 500000:
        raise ValueError("insufficient fixture capital")


def records(frame):
    return json.loads(frame.to_json(orient="records", date_format="iso"))


def metrics(result):
    keys = "sessions trades net_profit end_equity win_rate max_drawdown sharpe sortino profit_factor total_return".split()
    return json.loads(pd.Series({k: result.metrics[k] for k in keys}).to_json())


def simulate(options, profile=None, day=None, cutoffs=None):
    f = profile["filters"] if profile else FUTURES
    validate(options)

    market = options["market"]
    portfolio = market == "both"
    models = list(MODELS.values()) if portfolio else [MODELS[market]]
    data = {c.symbol: fixture(c.symbol, 16) for c in models}
    params = dict(fast=options["fast"], slow=options["slow"], contracts=options["lots"])
    params.update({k: f[k] for k in ("rsi_min", "rsi_max", "atr_min", "trend")})
    if day:
        portfolio = True
        cutoffs = cutoffs or {}
        by_model = {
            c.__name__: params
            | {"cutoff": cutoffs.get(c.__name__, cutoffs.get("*", 0))}
            for c in models
        }
    settings = dict(
        data=data if portfolio else data[models[0].symbol],
        start=day or "2026-03-02",
        end=day,
        capital=options["capital"],
        max_daily_loss=options["loss"],
        max_trades_per_day=options["limit"],
        entry_from=f["start"],
        entry_until=f["end"],
        square_off="15:05",
        costs=costs.CostModel(brokerage=costs.flat(20)),
        slippage=bt.ticks(1),
    )
    if portfolio:
        if not day:
            by_model = {c.__name__: params for c in models}
        result = bt.backtest(
            models,
            **settings,
            params=by_model if len(models) > 1 else by_model[models[0].__name__],
            account_capital=options["capital"],
            account_max_daily_loss=options["loss"],
            account_max_trades_per_day=options["limit"],
        )
    else:
        result = bt.backtest(models[0], **settings, params=params)
    return result, data, models, params, settings


def research(folder, options, profile=None):
    result, data, models, params, settings = simulate(options, profile)
    folder.mkdir()
    portfolio = options["market"] == "both"
    summary = dict(
        metrics(result), mode="MOCK", gate="HOLD", engine="OpenAlgo", **options
    )
    if profile:
        summary["profile"] = profile
    trade_table = result.trades.copy()
    for col in ["entry_time", "exit_time"] if not trade_table.empty else []:
        trade_table[col] = (
            trade_table[col].dt.tz_convert("Asia/Kolkata").dt.strftime("%d %b %H:%M")
        )
    series = result.equity if portfolio else result.equity["equity_rupees"]
    equity = series.groupby(
        result.equity.index.tz_convert("Asia/Kolkata").strftime("%Y-%m-%d")
    ).last()
    output = dict(
        summary=summary,
        playback=[
            {
                "day": str(day),
                "times": values.index.strftime("%H:%M").tolist(),
                "balances": values.round(2).tolist(),
            }
            for day, values in series.groupby(
                series.index.tz_convert("Asia/Kolkata").strftime("%d %b")
            )
        ],
        equity=records(equity.rename("balance").rename_axis("day").reset_index()),
        trades=records(
            trade_table[
                "symbol entry_time exit_time entry_units entry_price_rupees exit_price_rupees net_pnl_rupees exit_reason".split()
            ]
        ),
        components={m: metrics(result.results[c.__name__]) for m, c in MODELS.items()}
        if portfolio
        else {},
    )
    mc = result.monte_carlo(simulations=1000, seed=42, resample="sessions")
    output["simulation"] = records(
        mc.percentiles[["final_return", "max_drawdown"]].reset_index()
    )
    if options["study"]:
        candidates = [params["fast"] + i for i in (-2, 0, 2)]
        search = dict(
            settings,
            params={k: v for k, v in params.items() if k != "fast"},
            fast=candidates,
            workers=1,
            objective="net_profit",
        )
        grid = bt.optimize(models[0], **search)
        walk = bt.walk_forward(models[0], **search, folds=2)
        output.update(
            grid=records(grid.table),
            folds=records(walk.folds.reset_index()),
            oos=float(walk.net_profit),
        )
    with ZipFile(folder / "mock-backup.zip", "w", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr("synthetic-tearsheet.html", result.tearsheet())
        bundle.writestr("trades.csv", trade_table.to_csv(index=False))
        bundle.writestr("equity.csv", result.equity.to_csv())
        bundle.writestr("research.json", json.dumps(output, allow_nan=False))
    return output
