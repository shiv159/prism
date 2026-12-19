"""Run pinned options strategies from complete OpenAlgo quote batches."""

from datetime import date, datetime, timedelta
import math
import hashlib
import json
import time
from uuid import uuid4
import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import costs, reference
from . import paper, terminal, allocation, strategies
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


def configuration(root, options=None):
    if options is None:
        options = dict(
            capital=20000,
            loss=1000,
            limit=4,
            legs=[dict(source="options", revision=0, leg="atm")],
        )
    if not isinstance(options, dict) or set(options) != {
        "capital",
        "loss",
        "limit",
        "legs",
    }:
        raise ValueError
    for key, lo, hi in [
        ("capital", 1000, 10000000),
        ("loss", 1, 1000000),
        ("limit", 1, 100),
    ]:
        if type(options[key]) is not int or not lo <= options[key] <= hi:
            raise ValueError
    legs = options["legs"]
    if not isinstance(legs, list) or not 1 <= len(legs) <= 4:
        raise ValueError
    library = strategies.Library(root)
    pinned = {}
    for name, leg in zip("ABCD", legs):
        if not isinstance(leg, dict) or set(leg) != {"source", "revision", "leg"}:
            raise ValueError
        profile = allocation.resolve_leg(library, leg)
        if profile["kind"] != "options" or any(
            item["source"] == leg["source"] and item["leg"] == leg["leg"]
            for item in pinned.values()
        ):
            raise ValueError
        pinned[name] = dict(**leg, profile=profile)
    return dict(options, legs=pinned, day=DAY, kind="options")


def digest(state):
    content = {k: v for k, v in state.items() if k != "digest"}
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


class Checkpoints(terminal.Desk):
    def commit(self, state):
        state["digest"] = digest(state)
        return super().commit(state)

    def checked(self, key):
        state = self.read(key)
        if not isinstance(state, dict):
            raise ValueError("Invalid stream snapshot")
        if (
            state.get("id") != key
            or state.get("digest") != digest(state)
            or state["config"]["day"] != DAY
        ):
            raise ValueError("Invalid stream checkpoint")
        return state


def history(root):
    desk = Checkpoints(root / "stream", None, None)
    result = []
    for path in sorted(
        desk.root.glob("*.json"), key=lambda x: x.stat().st_mtime_ns, reverse=True
    ):
        try:
            state = desk.checked(path.stem)
            if not state.get("complete"):
                result.append(
                    dict(
                        id=path.stem,
                        time=state["timeline"][-1]["time"],
                        legs=len(state["config"]["legs"]),
                    )
                )
        except (ValueError, KeyError, TypeError, IndexError):
            continue  # Legacy and corrupt files cannot be resumed.
    return result


class Stream:
    def __init__(self, root, options=None):
        self.desk = Checkpoints(root / "stream", None, None)
        self.state = dict(
            id=uuid4().hex,
            config=configuration(root, options),
            inputs=[],
            halted=False,
            cursor=0,
            timeline=[],
        )
        self.bars = []
        self.prices = {s: [] for s in CONTRACTS}
        self.batch = {}
        self.stamp = None
        self.cursor = 0
        self.report = dict(
            minutes=0,
            status="Waiting",
            orders=[],
            config=self.state["config"],
            id=self.state["id"],
        )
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
        self.state["inputs"].append(
            [
                int(at.timestamp()),
                spot["open"],
                spot["high"],
                spot["low"],
                spot["close"],
                self.bars[-1].vix,
                {s: q[-1] for s, q in self.prices.items()},
            ]
        )
        self.execute(at)

    @classmethod
    def recover(cls, root, key):
        run = cls(root)
        state = run.desk.checked(key)
        n = len(state["inputs"])
        if (
            state.get("complete")
            or not 1 <= n <= 375
            or state["cursor"] != n - 1
            or len(state["timeline"]) != n
        ):
            raise ValueError("Invalid stream cursor")
        run.state = state
        for i, (stamp, o, h, low, c, v, prices) in enumerate(state["inputs"]):
            at = OPEN + timedelta(minutes=i)
            if stamp != int(at.timestamp()) or set(prices) != set(CONTRACTS):
                raise ValueError("Gap in saved inputs")
            run.bars.append(Bar(at, o, h, low, c, v))
            for symbol, price in prices.items():
                run.prices[symbol].append(price)
        run.halt = state["halted"]
        run.cursor = n - 1
        run.execute(at, recovering=True)
        if state.get("flatten_requested"):
            run.halt = True
            run.report["flatten_requested"] = True
        if run.report["status"] not in ("Synced", "Closed"):
            raise ValueError("Paper ownership unresolved")
        return run

    def request_flatten(self):
        self.halt = True
        if self.cursor:
            self.state["flatten_requested"] = True
            self.desk.commit(self.state)
        self.report = self.report | dict(flatten_requested=True)

    def execute(self, at, recovering=False):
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
        config = self.state["config"]
        models = []
        losses = {}
        limits = {}
        for name, item in config["legs"].items():
            profile = item["profile"]
            settings = profile["settings"]
            rule = Orb(
                name,
                offset=int(item["leg"] == "otm"),
                rr=settings["rr"],
                filters=profile["filters"],
            )
            models.append(adapter(rule, settings["lots"]))
            losses[name] = settings.get("loss") or None
            limits[name] = settings.get("limit") or None
        result = bt.backtest(
            models,
            data=frames,
            capital=config["capital"],
            account_capital=config["capital"],
            account_max_daily_loss=config["loss"],
            account_max_trades_per_day=config["limit"],
            max_daily_loss=losses,
            max_trades_per_day=limits,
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
        if recovering:
            if rows[-1]["positions"] != self.state["timeline"][-1]["positions"]:
                raise ValueError("Restored holdings differ")
        else:
            self.state["timeline"].append(rows[-1])
        self.state.update(cursor=self.cursor, halted=halting)
        visible = paper.sync(self.desk, self.state, "none")
        info = visible["paper"]
        self.cursor += 1
        self.finished = (
            halting
            or self.cursor == 375
            or (at.hour >= 15 and not rows[-1]["positions"])
            or info["status"] != "Synced"
            or (
                not rows[-1]["positions"]
                and len(info["confirmed"]) >= 2 * config["limit"]
            )
        )
        status = info["status"]
        if self.finished and status == "Synced":
            status = "Closed" if not rows[-1]["positions"] else "Unconfirmed"
        if status == "Closed":
            self.state["complete"] = True
            self.desk.commit(self.state)
        self.report = dict(
            config=config,
            recovered=info["recovered"],
            rejected=[o for o in visible["orders"] if o["status"] == "Rejected"],
            minutes=self.cursor,
            status=status,
            orders=list(info["confirmed"]),
            time=rows[-1]["time"],
            equity=rows[-1]["equity"],
            positions=rows[-1]["positions"],
            id=self.state["id"],
        )
