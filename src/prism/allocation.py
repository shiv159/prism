"""Matched-session experiments. The OpenAlgo SDK owns every fill and account."""

from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

import openalgo.backtest as bt
from openalgo.backtest import costs

from . import native
from .core import Orb
from .data import load, store
from .history import schedule
from .replay import option_inputs
from .strategies import FUTURES, OPTIONS

LEGS = {"options": ("atm", "otm"), "futures": ("NIFTY", "BANKNIFTY")}
BUILTINS = {
    "options": dict(
        kind="options",
        name="NIFTY ORB",
        revision=0,
        filters=OPTIONS,
        settings=dict(strategy="both", lots=1, rr=2, loss=0, limit=0),
    ),
    "futures": dict(
        kind="futures",
        name="EMA 10/40",
        revision=0,
        filters=FUTURES,
        settings=native.DEFAULTS | dict(market="both"),
    ),
}


def resolve_leg(library, leg):
    source, side = leg["source"], leg["leg"]
    if (
        not isinstance(source, str)
        or not isinstance(side, str)
        or type(leg["revision"]) is not int
    ):
        raise ValueError
    profile = BUILTINS.get(source)
    if profile is None:
        profile = library.resolve(source, leg["revision"])
        if not profile["enabled"]:
            raise ValueError("Strategy is disabled.")
    if profile["revision"] != leg["revision"]:
        raise ValueError("Strategy version changed.")
    s = profile["settings"]
    if side not in LEGS[profile["kind"]] or s.get("strategy", s.get("market")) not in (
        "both",
        side,
    ):
        raise ValueError("Leg not available for this strategy.")
    return profile


def members(body, library):
    if not isinstance(body, dict) or set(body) != {
        "capital",
        "ticks",
        "dataset",
        "first",
        "last",
        "loss",
        "limit",
        "legs",
    }:
        raise ValueError("Invalid experiment.")
    for key, lo, hi in [
        ("capital", 10000, 10000000),
        ("ticks", 0, 10),
        ("loss", 0, 1000000),
        ("limit", 0, 100),
    ]:
        if type(body[key]) is not int or not lo <= body[key] <= hi:
            raise ValueError("Invalid " + key)
    if not isinstance(body["legs"], list) or not 2 <= len(body["legs"]) <= 4:
        raise ValueError("Select two to four legs.")
    seen = set()
    result = {}
    for name, leg in zip("ABCD", body["legs"]):
        if not isinstance(leg, dict) or set(leg) != {
            "source",
            "revision",
            "leg",
            "weight",
        }:
            raise ValueError("Invalid strategy selection.")
        source, side, weight = leg["source"], leg["leg"], leg["weight"]
        if (
            not isinstance(source, str)
            or not isinstance(side, str)
            or type(leg["revision"]) is not int
        ):
            raise ValueError("Invalid strategy ID.")
        if type(weight) is not int or not 1 <= weight < 100:
            raise ValueError("Weights must be positive whole percentages.")
        if (source, side) in seen:
            raise ValueError("A strategy leg can appear only once.")
        seen.add((source, side))
        profile = resolve_leg(library, leg)
        result[name] = dict(
            **leg, profile=profile, budget=body["capital"] * weight / 100
        )
    if sum(x["weight"] for x in result.values()) != 100:
        raise ValueError("Weights must total 100%.")
    return result


def prepare(body, group, catalog):
    first, last = body["first"], body["last"]
    if (
        not all(isinstance(d, str) and d in schedule() for d in (first, last))
        or first >= last
    ):
        raise ValueError("Choose at least two trading sessions.")
    frames = {}
    has_options = any(x["profile"]["kind"] == "options" for x in group.values())
    if has_options:
        frame = catalog.select(body["dataset"], first, last)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mock.duckdb"
            store(path, frame)
            adapter, frames, *_ = option_inputs(*load(path), body["ticks"] * 0.05, None)
    elif body["dataset"] != "sample":
        raise ValueError("Futures use only the built-in sample.")
    models = []
    settings = {
        k: {}
        for k in (
            "params",
            "entry_from",
            "entry_until",
            "square_off",
            "max_daily_loss",
            "max_trades_per_day",
        )
    }
    for name, item in group.items():
        p = item["profile"]
        s, f, side = p["settings"], p["filters"], item["leg"]
        future = p["kind"] == "futures"
        if future:
            cls = type(name, (native.MODELS[side],), {})
            if cls.symbol not in frames:
                frames[cls.symbol] = native.fixture(cls.symbol, 16)
            params = dict(fast=s["fast"], slow=s["slow"], contracts=s["lots"])
            params.update({k: f[k] for k in ("rsi_min", "rsi_max", "atr_min", "trend")})
        else:
            cls = adapter(
                Orb(name, offset=int(side == "otm"), rr=s["rr"], filters=f), s["lots"]
            )
            params = {}
        models.append(cls)
        settings["params"][name] = params
        settings["entry_from"][name] = f["start"] if future else None
        settings["entry_until"][name] = f["end"] if future else None
        settings["square_off"][name] = "15:05" if future else None
        settings["max_daily_loss"][name] = s.get("loss") or None
        settings["max_trades_per_day"][name] = s.get("limit") or None
    return dict(
        strategy=models,
        data=frames,
        start=first,
        end=last,
        **settings,
        costs=costs.CostModel(brokerage=costs.flat(20)),
        slippage=bt.ticks(body["ticks"]) if body["ticks"] else 0,
    )


def closes(series):
    return (
        series.groupby(series.index.tz_convert("Asia/Kolkata").strftime("%Y-%m-%d"))
        .last()
        .round(2)
        .to_dict()
    )


def describe(result, standalone):
    parts = {}
    for name, part in result.results.items():
        detail = json.loads(result.contribution.loc[name].to_json())
        rejected = result.orders.loc[
            (result.orders.strategy == name) & result.orders.reject_code.notna(),
            "reject_code",
        ]
        parts[name] = dict(
            rejected=int(len(rejected)),
            reasons=rejected.value_counts().to_dict(),
            metrics=native.metrics(part),
            contribution=detail,
            curve=closes(part.equity.equity_rupees),
        )
    out = dict(parts=parts, correlation=json.loads(result.correlation.to_json()))
    if not standalone:
        mc = result.monte_carlo(simulations=1000, seed=42, resample="sessions")
        out.update(
            metrics=native.metrics(result),
            curve=closes(result.equity),
            peak_margin=float(result.account.margin_rupees.max()),
            risk_events=len(result.risk_events),
            rejected=int(result.orders.reject_code.notna().sum()),
            refused=int(result.contribution.orders_refused.sum()),
            simulation=native.records(
                mc.percentiles[["final_return", "max_drawdown"]].reset_index()
            ),
        )
    return out


def check_legs(settings, total, archive):
    """Use exactly the standalone parameters, with no account-wide limits."""
    per_leg = {
        "params",
        "entry_from",
        "entry_until",
        "square_off",
        "max_daily_loss",
        "max_trades_per_day",
    }
    checks = {}
    for cls in settings["strategy"]:
        name = cls.__name__
        args = {
            k: v[name] if k in per_leg else v
            for k, v in settings.items()
            if k != "strategy"
        }
        result = bt.robustness(cls, **args, capital=total, checks="quick")
        checks[name] = native.records(result.verdicts)
        archive.writestr(name + "-robustness.html", result.tearsheet())
    return checks


def compare(root, body, library, catalog):
    group = members(body, library)
    settings = prepare(body, group, catalog)
    total = body["capital"]
    key = uuid4().hex
    output = dict(
        id=key,
        created=datetime.now(timezone.utc).isoformat(),
        mode="MOCK",
        inputs=body,
        members=group,
        scenarios={},
    )
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / "report"
        folder.mkdir()
        with ZipFile(folder / "report.zip", "w", compression=ZIP_DEFLATED) as archive:
            for scenario in ("fixed", "shared", "standalone"):
                isolated = scenario == "standalone"
                budgets = {
                    name: item["budget"] if scenario == "fixed" else total
                    for name, item in group.items()
                }
                result = bt.backtest(
                    **settings,
                    capital=budgets,
                    account_capital=total * len(group) if isolated else total,
                    pool="shared" if scenario == "shared" else "separate",
                    account_max_daily_loss=None if isolated else body["loss"] or None,
                    account_max_trades_per_day=None
                    if isolated
                    else body["limit"] or None,
                )
                if any(
                    result.account.groupby(result.account.index.date)
                    .last()
                    .margin_rupees
                    != 0
                ):
                    raise ValueError("Open exposure at the session boundary")
                output["scenarios"][scenario] = describe(result, isolated)
                archive.writestr(
                    scenario + "-orders.csv", result.orders.to_csv(index=False)
                )
                archive.writestr(
                    scenario + "-trades.csv", result.trades.to_csv(index=False)
                )
                if not isolated:
                    archive.writestr(scenario + "-account.csv", result.account.to_csv())
                    archive.writestr(scenario + "-tearsheet.html", result.tearsheet())
            output["checks"] = check_legs(settings, total, archive)
            data = json.dumps(output, allow_nan=False).encode()
            archive.writestr("comparison.json", data)
        (folder / "result.json").write_bytes(data)
        (folder / "index.json").write_text(
            json.dumps({k: output[k] for k in ("id", "created", "inputs")}),
            encoding="utf8",
        )
        folder.rename(root / key)
    return data
