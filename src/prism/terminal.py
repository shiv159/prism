"""Expose only elapsed OpenAlgo bars to an offline simulation client."""

from collections import defaultdict
from datetime import timedelta
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd

from . import native, paper
from .core import Orb
from .data import store, load
from .history import schedule
from .replay import replay


def clock(at):
    return at.strftime("%H:%M")


def ledger(result, frames, *, partial=False):
    """Index SDK events at the first completed minute containing the event."""
    changes = defaultdict(list)
    fills = defaultdict(list)
    orders = defaultdict(list)
    risks = defaultdict(list)
    for row in result.net_positions.itertuples():
        changes[row.slice_ts].append(row)
    for row in result.fills.itertuples():
        fills[row.slice_ts].append(row)
    for row in result.orders.itertuples():
        orders[row.time.value].append(row)
    for row in result.risk_events.itertuples():
        risks[row.slice_ts].append(row)
    positions = {}
    entries = {}
    timeline = []
    for at, account in result.account.iterrows():
        start = at - timedelta(minutes=1)
        key = start.value
        executions = {}
        for fill in fills[key]:
            executions[fill.strategy, fill.order_id] = fill
            if fill.side == "BUY":
                entries[fill.symbol, fill.strategy] = fill.price_rupees
        for change in changes[key]:
            # OpenAlgo's holders label can contain multiple owners. Its
            # per-strategy units preserve attribution on a shared contract.
            for owner in result.results:
                units = getattr(change, owner + "_units")
                if units:
                    positions[change.symbol, owner] = units
                else:
                    positions.pop((change.symbol, owner), None)
        holdings = []
        for (symbol, owner), units in positions.items():
            part = result.results[owner].equity.loc[at]
            holdings.append(
                dict(
                    symbol=symbol,
                    owner=owner,
                    qty=int(units),
                    entry=entries[symbol, owner],
                    mark=float(frames[symbol].at[start, "close"]),
                    pnl=float(part.unrealized_rupees),
                )
            )
        tickets = []
        for order in orders[key]:
            fill = executions.get((order.strategy, order.order_id))
            tickets.append(
                dict(
                    id=f"{order.strategy}-{order.order_id}",
                    at=clock(order.time),
                    strategy=order.strategy,
                    symbol=order.symbol,
                    side=order.side,
                    status=order.status,
                    qty=int(order.quantity_units or order.filled_units),
                    filled=int(order.filled_units),
                    price=order.average_fill_rupees if fill else None,
                    reason=fill.reason
                    if fill
                    else (None if pd.isna(order.reject_code) else order.reject_code),
                )
            )
        # Engine-forced exits may have a fill but no submitted order ID.
        for fill in fills[key]:
            if pd.isna(fill.order_id):
                tickets.append(
                    dict(
                        id=None,
                        at=clock(fill.time),
                        strategy=fill.strategy,
                        symbol=fill.symbol,
                        side=fill.side,
                        status="SDK exit",
                        qty=int(fill.quantity_units),
                        filled=int(fill.quantity_units),
                        price=fill.price_rupees,
                        reason=fill.reason,
                    )
                )
        alerts = [
            dict(
                at=clock(event.time),
                name=event.name,
                strategy=event.strategy,
                value=None if pd.isna(event.observed_rupees) else event.observed_rupees,
            )
            for event in risks[key]
        ]
        parts = [part.equity.loc[at] for part in result.results.values()]
        timeline.append(
            dict(
                time=clock(at),
                equity=account.equity_rupees,
                cash=account.free_cash_rupees,
                margin=account.margin_rupees,
                risk_pnl=account.daily_loss_rupees,
                realized=sum(p.realized_rupees for p in parts),
                unrealized=sum(p.unrealized_rupees for p in parts),
                fees=sum(p.costs_rupees for p in parts),
                positions=holdings,
                orders=tickets,
                alerts=alerts,
            )
        )
    if not partial and (len(timeline) != 375 or timeline[-1]["positions"]):
        raise ValueError("Expected a complete flat-ending mock session")
    return timeline


def simulate(catalog, config, cutoffs=None):
    s = config["settings"]
    day = config["day"]
    profile = config["profile"]
    if config["kind"] == "futures":
        result, frames, *_ = native.simulate(s, profile, day, cutoffs)
    else:
        frame = catalog.select(s.get("dataset", "sample"), day, day)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.duckdb"
            store(path, frame)
            bars, quotes = load(path)
        rules = [
            Orb(
                name,
                offset=i,
                rr=s["rr"],
                filters=profile["filters"] if profile else None,
            )
            for i, name in enumerate(("atm", "otm"))
            if s["strategy"] in (name, "both")
        ]
        result, frames = replay(
            bars,
            quotes,
            rules,
            terminal=True,
            cutoffs=cutoffs,
            **{k: s[k] for k in ("lots", "capital", "slip", "loss", "limit")},
        )
    return ledger(result, frames)


class Conflict(Exception):
    pass


class Desk:
    """One local account per simulation. The workspace serializes cursor updates."""

    def __init__(self, root, catalog, library):
        self.root = root / "terminal"
        self.root.mkdir(exist_ok=True, parents=True)
        self.catalog = catalog
        self.library = library

    def path(self, key):
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError
        return self.root / (key + ".json")

    def read(self, key):
        path = self.path(key)
        if not path.is_file():
            raise ValueError
        return json.loads(path.read_text(encoding="utf8"))

    def history(self):
        """List saved cursors only, never later account state."""
        items = []
        for path in sorted(
            self.root.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True
        ):
            state = self.read(path.stem)
            config = state["config"]
            row = state["timeline"][state["cursor"]]
            items.append(
                dict(
                    id=state["id"],
                    name=config["profile"]["name"]
                    if config["profile"]
                    else config["kind"],
                    day=config["day"],
                    time=row["time"],
                    halted=state["halted"],
                    equity=row["equity"],
                )
            )
        return items

    def commit(self, state):
        path = self.path(state["id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, allow_nan=False), encoding="utf8")
        tmp.replace(path)
        return self.visible(state)

    @staticmethod
    def visible(state):
        i = state["cursor"]
        rows = state["timeline"][: i + 1]
        return dict(
            id=state["id"],
            cursor=i,
            config=state["config"],
            halted=state["halted"],
            stopped=state.get("stopped", {}),
            current=rows[-1],
            paper=state.get("paper"),
            equity=[r["equity"] for r in rows],
            orders=[o for r in rows for o in r["orders"]],
            alerts=[a for r in rows for a in r["alerts"]],
        )

    def start(self, body):
        if set(body) != {"action", "day", "source", "revision", "loss", "limit"}:
            raise ValueError
        source = body["source"]
        day = body["day"]
        if not isinstance(day, str) or day not in schedule():
            raise ValueError
        profile = None
        if source == "options":
            s = dict(strategy="both", lots=1, capital=20000, rr=2, slip=0.05)
            kind = "options"
        elif source == "futures":
            s = native.DEFAULTS | dict(market="both", limit=8, loss=100000)
            kind = "futures"
        else:
            profile = self.library.resolve(source, body["revision"])
            if not profile["enabled"]:
                raise ValueError
            kind = profile["kind"]
            s = profile["settings"].copy()
            if kind == "options" and not s.get("first", "2026-03-10") <= day <= s.get(
                "last", "2026-03-10"
            ):
                raise ValueError
        for field, maximum in (("loss", 1000000), ("limit", 100)):
            n = body[field]
            if type(n) is not int or not 1 <= n <= maximum:
                raise ValueError
            if s.get(field) and n > s[field]:
                raise ValueError
            s[field] = n
        if kind == "futures":
            s["study"] = False
            native.validate(s)
        config = dict(day=day, kind=kind, profile=profile, settings=s)
        return self.commit(
            dict(
                id=uuid4().hex,
                cursor=0,
                config=config,
                halted=False,
                timeline=simulate(self.catalog, config),
            )
        )

    def command(self, body):
        if not isinstance(body, dict):
            raise ValueError
        action = body.get("action")
        if action == "start":
            return self.start(body)
        state = self.read(body.get("id"))
        if action == "resume":
            return self.visible(state)
        index = state["cursor"]
        if action == "paper":
            if (
                set(body) != {"id", "cursor", "action", "fault"}
                or not isinstance(body["fault"], str)
                or type(body["cursor"]) is not int
            ):
                raise ValueError
            if body["cursor"] != index:
                raise Conflict
            return paper.sync(self, state, body["fault"])
        if state["halted"] or index == 374 or body.get("cursor") != index:
            raise Conflict
        if action in ("halt", "close"):
            owner = "*" if action == "halt" else body.get("owner")
            row = state["timeline"][index]
            if action == "close" and not any(
                p["owner"] == owner for p in row["positions"]
            ):
                raise Conflict
            hour, minute = map(int, row["time"].split(":"))
            stopped = state.setdefault("stopped", {})
            stopped[owner] = hour * 60 + minute
            revised = simulate(self.catalog, state["config"], stopped)
            if revised[: index + 1] != state["timeline"][: index + 1]:
                raise Conflict
            for later in revised[index + 1 :]:
                if any(owner in ("*", p["owner"]) for p in later["positions"]):
                    raise Conflict
                if any(
                    owner in ("*", o["strategy"]) and o["side"] == "BUY" and o["filled"]
                    for o in later["orders"]
                ):
                    raise Conflict
            state.update(
                cursor=index + 1,
                halted=action == "halt",
                timeline=revised[: index + 2] if action == "halt" else revised,
            )
        elif action == "advance":
            step = body.get("step")
            if type(step) is not int or not 1 <= step <= 30:
                raise ValueError
            state["cursor"] = min(index + step, 374)
        else:
            raise ValueError
        if state.get("paper", {}).get("status") == "Synced":
            return paper.sync(self, state)
        return self.commit(state)
