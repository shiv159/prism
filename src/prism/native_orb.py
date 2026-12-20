"""Mock NIFTY ORB only. The pinned OpenAlgo kernel owns every order and fill."""

from collections import namedtuple
from importlib.metadata import version
from math import fsum

import numpy as np
import openalgo.backtest as bt
import pandas as pd
from openalgo.backtest import calendar, costs, reference

from .core import Orb, exit_reason
from .data import IST
from .history import LEGS

SDK = version("openalgo")
Spot = namedtuple("Spot", "at open high low close vix")


def orders(bars, settings):
    """Group identical instructions, never P&Ls. Spot prefix decisions need no option price.

    A one-lot order must fill at the next open. The kernel ledger below checks
    this assumption before any score is used. A rejection invalidates the run.
    """
    from dataclasses import replace

    paths = [[] for _ in settings]
    for base in range(0, len(bars), 375):
        day = bars[base : base + 375]
        rule = Orb("Dynamic")
        latches = [0] * len(settings)
        busy = [-1] * len(settings)
        for i in range(19, len(day), 5):
            # Sentinel lets the shared rule tell us whether this close resets
            # the latch, including while a position is held.
            rule.latch = 2
            proposal = rule.decide(day[: i + 1])
            if not rule.latch:
                latches = [0] * len(settings)
            if not proposal:
                continue
            direction = proposal.direction
            price = day[i].close
            exits = {}
            for k, (distance, reward) in enumerate(settings):
                if i <= busy[k] or latches[k] == direction:
                    continue
                if reward not in exits:
                    signal = replace(
                        proposal, target=price + reward * (price - proposal.stop)
                    )
                    exits[reward] = next(
                        j for j in range(i + 1, 375) if exit_reason(signal, day[j])
                    )
                busy[k] = exits[reward]
                latches[k] = direction
                leg = LEGS.index(
                    (proposal.strike + 50 * direction * distance, proposal.side)
                )
                paths[k].append((leg, base + i, base + busy[k]))
    groups = {}
    for k, path in enumerate(paths):
        groups.setdefault(tuple(path), []).append(k)
    return groups


def native(expiry, days, frame, pairs):
    if SDK != "2.4.1":
        raise RuntimeError("Use the public SDK benchmark for this OpenAlgo version")
    from openalgo.backtest._calendar_convert import native_attr
    from openalgo.backtest._causality_checks import IndicatorChecks
    from openalgo.backtest._engine import instrument_dict
    from openalgo.backtest._market import market_settings
    from openalgo.backtest._optimize import _run_arguments
    from openalgo.backtest._run_check import check_run

    # Only called with Archive.fetch's validated synthetic session frame.
    index = pd.DatetimeIndex(pd.to_datetime(frame.timestamp)).tz_localize(IST)
    bars = list(
        map(
            Spot,
            index.to_pydatetime(),
            *(frame[k].to_numpy() for k in ("open", "high", "low", "close", "vix")),
        )
    )
    groups = orders(bars, pairs)
    active = sorted({leg for path in groups for leg, _, _ in path} or {0})
    terms = {}
    for leg in active:
        name = reference.format_symbol("NIFTY", expiry, *LEGS[leg])
        term = reference.default_tables().instrument(
            name, "NFO", expiry, calendar=calendar.default_calendar()
        )
        if term.symbol != name or term.last_trading_day != expiry:
            raise ValueError("Dated option contract mismatch")
        terms[name] = term

    class MockOrb(bt.Strategy):
        symbols = tuple(terms)
        exchange = "NFO"
        interval = "1m"

        def on_bar(self, bar):
            raise RuntimeError("This template resolves SDK settings only")

    args = _run_arguments(
        None,
        dict(
            start=str(days[0].date()),
            end=str(days[-1].date()),
            instrument=terms,
            capital=100000,
            slippage=bt.ticks(1),
            costs=costs.CostModel(brokerage=costs.flat(20)),
        ),
    )
    prepared = check_run(MockOrb, args, checks=IndicatorChecks("mock-orb"))
    if tuple(prepared.plan.symbols) != tuple(terms):
        raise ValueError("Unexpected contract ordering")
    cal = prepared.session_calendar()._cal
    config = (
        prepared.plan.native_config(deliver_events=False)
        | market_settings(
            prepared.plan,
            prepared.instruments,
            dict(
                costs=args["costs"],
                slippage=args["slippage"],
                margin=prepared.plan.margin,
            ),
        ).config
    )
    engine = native_attr("Engine")
    specs = dict(zip(active, map(instrument_dict, prepared.instruments), strict=True))
    if prepared.plan.base != "1m" or len(bars) != 375 * len(days):
        raise ValueError("Expected full one-minute sessions")
    times = index.as_unit("ns").asi8
    volume = np.full(len(times), 10000, dtype=np.float64)
    arrays = {}
    for leg in active:
        strike, side = LEGS[leg]
        premium = np.ascontiguousarray(frame[f"{strike}{side}"], dtype=np.float64)
        arrays[leg] = (times, premium, premium, premium, premium, volume)
    scores = [None] * len(pairs)
    for path, indices in groups.items():
        legs = sorted({leg for leg, _, _ in path} or {active[0]})
        cfg = config | dict(market=[config["market"][active.index(j)] for j in legs])
        e = engine(cal, cfg, [specs[j] for j in legs], [arrays[j] for j in legs])
        score = execute_path(e, legs, path, times, specs)
        for index in indices:
            scores[index] = score
    return scores, len(groups)


def execute_path(e, legs, path, times, specs):
    """Send dated one-lot orders to the SDK at each decision close."""
    from openalgo.backtest._orders import request

    advance = e.advance
    for leg, entry, leave in path:
        slot = legs.index(leg)
        for boundary, order in (
            (
                entry,
                request(slot, "BUY", "MIS", quantity=dict(kind="lots", value=1)),
            ),
            (
                leave,
                request(
                    slot,
                    "SELL",
                    "MIS",
                    quantity=dict(kind="fraction", value=1.0),
                    reduce_only=True,
                ),
            ),
        ):
            # SDK calendars can contain omitted special sessions between dates.
            target = int(times[boundary + 1])
            while True:
                kind, now, _, _, _ = advance()
                if kind == "finished" or now > target:
                    raise RuntimeError("Missing SDK decision close")
                if now == target:
                    break
            if e.submit(order)[0] != "submitted":
                raise RuntimeError("Unexpected native order rejection")
    while advance()[0] != "finished":
        pass
    result = e.finish()
    t = result["trades"]
    if len(t["trade_id"]) != len(path) or any(
        s != "Filled" for s in result["orders"]["status"]
    ):
        raise RuntimeError("Incomplete native fills")
    for i, (leg, entry, leave) in enumerate(path):
        if (
            legs[t["instrument"][i]] != leg
            or t["entry_ts"][i] != times[entry + 1]
            or t["exit_ts"][i] != times[leave + 1]
            or t["entry_units"][i] != specs[leg]["lot_size"]
            or t["exit_reason"][i] != "signal"
        ):
            raise RuntimeError("Native order lifecycle mismatch")
    net = fsum(t["net_pnl_rupees"])
    if abs(net - (result["equity"]["equity_rupees"][-1] - 100000)) > 0.01:
        raise RuntimeError("Native equity and ledger disagree")
    return net, len(path)
