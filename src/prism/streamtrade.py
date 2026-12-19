"""Run a one-lot ATM paper strategy from complete OpenAlgo quote batches."""

from datetime import date, datetime, timedelta
import math
import time
from uuid import uuid4
import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import costs, reference
from . import paper, terminal
from .core import Orb, Bar
from .data import IST
from .history import LEGS, schedule
from .replay import strategy_inputs

DAY = "2026-03-10"
OPEN = datetime.fromisoformat(DAY + "T09:15").replace(tzinfo=IST)
EXPIRY = date.fromisoformat(schedule()[DAY])
CONTRACTS = {reference.format_symbol("NIFTY", EXPIRY, k, s): f"{k}{s}" for k, s in LEGS}
INDICES = ("NIFTY", "BANKNIFTY", "INDIAVIX")
UNIVERSE = [dict(exchange="NSE_INDEX", symbol=s) for s in INDICES] + [
    dict(exchange="NFO", symbol=s) for s in CONTRACTS
]


def packets(row, stamp):
    # Mock producer only. ltt identifies the synthetic minute, timestamp the delivery.
    at = int(datetime.fromisoformat(row["timestamp"]).replace(tzinfo=IST).timestamp())
    for instrument in UNIVERSE:
        symbol = instrument["symbol"]
        if symbol == "NIFTY":
            values = {k: row[k] for k in ("open", "high", "low", "close")}
        else:
            price = (
                row["vix"]
                if symbol == "INDIAVIX"
                else 48000 + row["close"] - 22000
                if symbol == "BANKNIFTY"
                else row[CONTRACTS[symbol]]
            )
            values = dict(open=price, high=price, low=price, close=price)
        yield dict(
            type="market_data",
            **instrument,
            mode=2,
            data=dict(**values, ltp=values["close"], timestamp=stamp, ltt=at),
        )


class Stream:
    def __init__(self, root):
        self.desk = terminal.Desk(root / "stream", None, None)
        self.state = dict(
            id=uuid4().hex,
            config=dict(day=DAY, kind="options"),
            halted=False,
            cursor=0,
            timeline=[],
        )
        self.bars = []
        self.prices = {s: [] for s in CONTRACTS}
        self.batch = {}
        self.stamp = None
        self.cursor = 0
        self.report = dict(minutes=0, status="Waiting", orders=[])
        self.halt = False
        self.finished = False

    def accept(self, msg):
        if self.finished:
            return
        symbol = msg.get("symbol")
        d = msg["data"]
        stamp = d.get("timestamp")
        at = OPEN + timedelta(minutes=self.cursor)
        if (
            type(stamp) is not int
            or not 0 <= time.time() * 1000 - stamp < 3000
            or d.get("ltt") != int(at.timestamp())
            or msg.get("mode") != 2
            or dict(symbol=symbol, exchange=msg.get("exchange")) not in UNIVERSE
        ):
            return
        if self.stamp != stamp:
            if self.stamp is not None and stamp < self.stamp:
                return
            self.batch = {}
            self.stamp = stamp
        if symbol in self.batch:
            return
        fields = ("open", "high", "low", "close", "ltp")
        if (
            any(
                type(d.get(k)) not in (int, float)
                or not math.isfinite(d[k])
                or d[k] <= 0
                for k in fields
            )
            or not d["low"]
            <= min(d["open"], d["close"])
            <= max(d["open"], d["close"])
            <= d["high"]
            or d["ltp"] != d["close"]
        ):
            return
        self.batch[symbol] = d
        if len(self.batch) != len(UNIVERSE):
            return
        spot = self.batch["NIFTY"]
        self.bars.append(
            Bar(
                at,
                spot["open"],
                spot["high"],
                spot["low"],
                spot["close"],
                self.batch["INDIAVIX"]["ltp"],
            )
        )
        for s in CONTRACTS:
            self.prices[s].append(self.batch[s]["open"])
        self.execute(at)

    def execute(self, at):
        times = [b.at for b in self.bars]
        frames = {
            s: pd.DataFrame(
                dict(open=q, high=q, low=q, close=q, volume=10000), index=times
            )
            for s, q in self.prices.items()
        }
        halting = self.halt
        cutoff = {"*": at.hour * 60 + at.minute} if halting else None
        adapter, *_ = strategy_inputs(
            self.bars, frames, {OPEN.date(): 0}, {OPEN.date(): EXPIRY}, cutoff
        )
        result = bt.backtest(
            [adapter(Orb("atm"), 1)],
            data=frames,
            capital=20000,
            account_capital=20000,
            account_max_daily_loss=1000,
            account_max_trades_per_day=4,
            slippage=bt.ticks(1),
            costs=costs.CostModel(brokerage=costs.flat(20)),
        )
        rows = terminal.ledger(result, frames, partial=True)
        # OpenAlgo can restate charges on earlier bars after an exit. Preserve
        # published marks and reject any change to executed orders.
        if len(rows) != len(times) or any(
            a["orders"] != b["orders"] for a, b in zip(self.state["timeline"], rows)
        ):
            raise ValueError("Stream revised elapsed events")
        self.state["timeline"].append(rows[-1])
        self.state.update(cursor=self.cursor, halted=halting)
        visible = paper.sync(self.desk, self.state, "none")
        info = visible["paper"]
        self.cursor += 1
        self.finished = (
            halting
            or self.cursor == 375
            or (at.hour >= 14 and not rows[-1]["positions"])
            or info["status"] != "Synced"
            or (not rows[-1]["positions"] and len(info["confirmed"]) >= 8)
        )
        status = info["status"]
        if self.finished and status == "Synced":
            status = "Closed" if not rows[-1]["positions"] else "Unconfirmed"
        self.report = dict(
            minutes=self.cursor,
            status=status,
            orders=list(info["confirmed"]),
            time=rows[-1]["time"],
            equity=rows[-1]["equity"],
            positions=rows[-1]["positions"],
            id=self.state["id"],
        )
