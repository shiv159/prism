"""Run pinned options and futures strategies from complete OpenAlgo quote batches."""

from datetime import date, datetime, timedelta
import math
import hashlib
import json
import time
from uuid import uuid4
import pandas as pd
import openalgo.backtest as bt
from openalgo.backtest import calendar, costs, reference
from . import paper, terminal, allocation, strategies, native, dhan, archive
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


BANK_EXPIRY = reference.default_tables().expiries(
    "BANKNIFTY", "NFO", DAY, "2026-04-30", calendar.Calendar()
)[0]
EXPIRIES = {"NIFTY": EXPIRY, "BANKNIFTY": BANK_EXPIRY}
CHAINS = {
    "NIFTY": CONTRACTS,
    "BANKNIFTY": {
        reference.format_symbol("BANKNIFTY", BANK_EXPIRY, k * 2, s): f"{k * 2}{s}"
        for k, s in LEGS
    },
}
FIELDS = ("open", "high", "low", "close")


def producer(strategy):
    rows = dhan.download(DAY, DAY).to_dict("records")
    if "BANKNIFTY" in strategy.indices:
        bank = archive.generate(
            "BANKNIFTY", [pd.Timestamp(OPEN)], 42, BANK_EXPIRY
        ).to_dict("records")
        for row, candle in zip(rows, bank):
            row["BANKNIFTY"] = {k: candle[k] for k in FIELDS}
            row.update({key: candle[key] for key in CHAINS["BANKNIFTY"].values()})
    for symbol in strategy.futures:
        candles = native.fixture(symbol, 16).loc[DAY]
        for row, (_, candle) in zip(rows, candles.iterrows()):
            row[symbol] = {k: float(candle[k]) for k in FIELDS}
    return rows


def packets(row, stamp, universe=UNIVERSE):
    at = int(datetime.fromisoformat(row["timestamp"]).replace(tzinfo=IST).timestamp())
    for instrument in universe:
        symbol = instrument["symbol"]
        if symbol == "NIFTY":
            values = {k: row[k] for k in FIELDS}
        elif symbol in row and isinstance(row[symbol], dict):
            values = row[symbol]
        else:
            if symbol == "INDIAVIX":
                price = row["vix"]
            elif symbol == "BANKNIFTY":
                price = 48000 + row["close"] - 22000
            else:
                market = "BANKNIFTY" if symbol.startswith("BANKNIFTY") else "NIFTY"
                price = row[CHAINS[market][symbol]]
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
        if not isinstance(leg, dict) or set(leg) not in (
            {"source", "revision", "leg"},
            {"source", "revision", "leg", "market"},
        ):
            raise ValueError
        profile = allocation.resolve_leg(library, leg)
        future = profile["kind"] == "futures"
        market = leg.get("market", leg["leg"] if future else "NIFTY")
        if market not in EXPIRIES or (
            future
            and (
                market != leg["leg"]
                or options["capital"] < 500000 * profile["settings"]["lots"]
            )
        ):
            raise ValueError
        if any(
            item["source"] == leg["source"]
            and item["leg"] == leg["leg"]
            and item["market"] == market
            for item in pinned.values()
        ):
            raise ValueError
        pinned[name] = leg | dict(profile=profile, market=market)
    return dict(options, legs=pinned, day=DAY, kind="options")


def digest(state):
    content = {k: v for k, v in state.items() if k != "digest"}
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def decision_records(state, requests):
    """Correlate the last closed spot bar with SDK orders and sandbox receipts."""
    book = iter(state["paper"]["confirmed"])
    for i, row in enumerate(state["timeline"]):
        for order in row["orders"]:
            owner = order["strategy"]
            leg = state["config"]["legs"][owner]
            market = leg.get("market", "NIFTY")
            symbol = order["symbol"]
            underlying = state["inputs"][i - 1] if i else {}
            if isinstance(underlying, list):
                spot = underlying[4]
            else:
                spot = underlying.get("index_close", {}).get(market)
                if spot is None and market in underlying.get("spots", {}):
                    spot = underlying["spots"][market][3]
            option = CHAINS[market].get(symbol)
            expiry = (
                EXPIRIES[market]
                if option
                else reference.default_tables()
                .instrument(symbol, "NFO", OPEN.date(), calendar=calendar.Calendar())
                .expiry
            )
            decision_at = OPEN + timedelta(minutes=i)
            signal = requests.get(market, {}).get((owner, decision_at))
            reason = order["reason"]
            if signal and order["filled"] and reason in ("signal", "entry"):
                reason = signal[1]
            fields = dict(
                strategy=leg["profile"]["name"],
                source=leg["source"],
                revision=leg["revision"],
                owner=owner,
                mode="MOCK",
                bar_close=decision_at.isoformat(),
                spot_close=spot,
                symbol=symbol,
                underlying=market,
                expiry=str(expiry),
                strike=int(option[:-2]) if option else None,
                side=option[-2:] if option else "FUT",
                quantity=order["qty"],
                action=order["side"],
                reason=reason,
                status=order["status"],
                sdk_order_id=order["id"],
            )
            confirmed = next(book, None) if order["filled"] else None
            if confirmed and any(
                confirmed[k] != fields[k] for k in ("owner", "action", "symbol")
            ):
                raise ValueError("Receipt attribution changed")
            yield dict(
                fields,
                decision_id=digest(fields),
                fill_price=order["price"],
                filled=order["filled"],
                paper_order_id=confirmed["broker_order_id"] if confirmed else None,
            )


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
        self.configure()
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

    def configure(self):
        legs = self.state["config"]["legs"].values()
        self.indices = sorted(
            {
                x.get("market", "NIFTY")
                for x in legs
                if x["profile"]["kind"] == "options"
            }
        )
        self.futures = sorted(
            {
                native.MODELS[x["leg"]].symbol
                for x in legs
                if x["profile"]["kind"] == "futures"
            }
        )
        self.spots = {m: [] for m in self.indices}
        self.prices = {s: [] for m in self.indices for s in CHAINS[m]}
        self.universe = [dict(exchange="NSE_INDEX", symbol=s) for s in INDICES] + [
            dict(exchange="NFO", symbol=s) for s in [*self.prices, *self.futures]
        ]
        self.models = {
            name: type(name, (native.MODELS[item["leg"]],), {})
            for name, item in self.state["config"]["legs"].items()
            if item["profile"]["kind"] == "futures"
        }
        self.futbars = {s: [] for s in self.futures}
        self.warm = {}
        for symbol in self.futures:
            bars = native.fixture(symbol, 16)
            bars = bars.loc[bars.index < OPEN].tail(3750)
            if len(bars) != 3750:
                raise ValueError("Missing warm-up")
            fingerprint = hashlib.sha256(bars.to_csv().encode()).hexdigest()
            hashes = self.state.setdefault("warmup", {})
            if hashes.setdefault(symbol, fingerprint) != fingerprint:
                raise ValueError("Warm-up changed")
            self.warm[symbol] = bars

    def append(self, at, record):
        if isinstance(record, list):  # earlier NIFTY-only checkpoints
            stamp, o, h, low, c, v, prices = record
            record = dict(
                stamp=stamp,
                spots={"NIFTY": [o, h, low, c]},
                vix=v,
                options=prices,
                futures={},
            )
        if (
            record["stamp"] != int(at.timestamp())
            or set(record["options"]) != set(self.prices)
            or set(record["spots"]) != set(self.indices)
            or set(record["futures"]) != set(self.futures)
        ):
            raise ValueError("Gap in saved inputs")
        for m in self.indices:
            self.spots[m].append(Bar(at, *record["spots"][m], record["vix"]))
        for s in self.prices:
            self.prices[s].append(record["options"][s])
        for s in self.futures:
            self.futbars[s].append(record["futures"][s])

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
            or dict(symbol=symbol, exchange=msg.get("exchange")) not in self.universe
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
        if len(self.batch) != len(self.universe):
            return
        record = dict(
            stamp=int(at.timestamp()),
            index_close={m: self.batch[m]["close"] for m in EXPIRIES},
            spots={m: [self.batch[m][k] for k in FIELDS] for m in self.indices},
            vix=self.batch["INDIAVIX"]["ltp"],
            options={s: self.batch[s]["open"] for s in self.prices},
            futures={s: [self.batch[s][k] for k in FIELDS] for s in self.futures},
        )
        self.append(at, record)
        self.state["inputs"].append(record)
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
        run.configure()
        for i, record in enumerate(state["inputs"]):
            at = OPEN + timedelta(minutes=i)
            run.append(at, record)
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
        times = pd.date_range(OPEN, periods=self.cursor + 1, freq="min")
        frames = {
            s: pd.DataFrame(
                dict(open=q, high=q, low=q, close=q, volume=10000), index=times
            )
            for s, q in self.prices.items()
        }
        halting = self.halt
        cutoff = {"*": at.hour * 60 + at.minute} if halting else None
        adapters = {}
        requests = {}
        for m in self.indices:
            adapters[m], _, requests[m], *_ = strategy_inputs(
                self.spots[m],
                {s: frames[s] for s in CHAINS[m]},
                {OPEN.date(): 0},
                {OPEN.date(): EXPIRIES[m]},
                cutoff,
                market=m,
            )
        for symbol in self.futures:
            frame = pd.DataFrame(self.futbars[symbol], index=times, columns=FIELDS)
            frame["volume"] = 10000
            frame.index = frame.index.tz_convert(self.warm[symbol].index.tz)
            frames[symbol] = pd.concat([self.warm[symbol], frame])
        config = self.state["config"]
        models = []
        losses, limits, params, entry, end, square = {}, {}, {}, {}, {}, {}
        for name, item in config["legs"].items():
            profile = item["profile"]
            settings = profile["settings"]
            filters = profile["filters"]
            market = item.get("market", "NIFTY")
            if profile["kind"] == "futures":
                models.append(self.models[name])
                params[name] = {
                    k: filters[k] for k in ("rsi_min", "rsi_max", "atr_min", "trend")
                } | dict(
                    contracts=settings["lots"],
                    fast=settings["fast"],
                    slow=settings["slow"],
                    cutoff=(cutoff or {}).get("*", 0),
                )
                entry[name], end[name], square[name] = (
                    filters["start"],
                    filters["end"],
                    "15:05",
                )
            else:
                rule = Orb(
                    name,
                    step=100 if market == "BANKNIFTY" else 50,
                    offset=int(item["leg"] == "otm"),
                    rr=settings["rr"],
                    filters=filters,
                )
                models.append(adapters[market](rule, settings["lots"]))
                params[name] = {}
                entry[name] = end[name] = square[name] = None
            losses[name] = settings.get("loss") or None
            limits[name] = settings.get("limit") or None
        result = bt.backtest(
            models,
            data=frames,
            start=DAY,
            params=params if len(models) > 1 else params["A"],
            entry_from=entry,
            entry_until=end,
            square_off=square,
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
            decisions=list(decision_records(self.state, requests)),
            alerts=visible["alerts"],
            risk=dict(
                exposure=round(
                    sum(
                        abs(float(part.equity.exposure_rupees.iloc[-1]))
                        for part in result.results.values()
                    ),
                    2,
                ),
                margin=rows[-1]["margin"],
                cash=rows[-1]["cash"],
                pnl=rows[-1]["risk_pnl"],
                entries=sum(o["action"] == "BUY" for o in info["confirmed"]),
            ),
            rejected=[o for o in visible["orders"] if o["status"] == "Rejected"],
            minutes=self.cursor,
            status=status,
            orders=list(info["confirmed"]),
            time=rows[-1]["time"],
            equity=rows[-1]["equity"],
            positions=rows[-1]["positions"],
            id=self.state["id"],
        )
