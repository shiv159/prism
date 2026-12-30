"""Offline NIFTY replay. The strategy sees only completed candles and recorded account reads."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from .backtest.fills import option_fill_price
from .core.decisions import (
    IST,
    ts_to_ist_date,
    ts_to_ist_time,
    validate_cutoffs,
    validate_entry_delay,
    validate_replay_mode,
)
from .core.reference import costs, option_entry_cost, option_round_trip_cost_breakdown
from .core.strike import resolve_option_strike
from .data.contract_planner import (
    _sha256_file,
    build_verified_option_view,
    expected_sessions,
    load_contract_terms,
    load_expiry_registry,
    session_contracts,
)
from .plugin_runtime import Runtime, check_session_dates, resample_minutes


def _sessions(path):
    prep = json.loads(path.read_text(encoding="utf-8"))
    files = {}
    for key in ("database", "contract_terms", "expiry_registry"):
        if not prep.get(key + "_path"):
            raise ValueError(f"Missing prepared {key}")
        files[key] = Path(prep[key + "_path"])
        if _sha256_file(files[key]) != prep.get(key + "_sha256"):
            raise ValueError(f"Prepared {key} hash mismatch")
    registry = load_expiry_registry(files["expiry_registry"])
    terms = load_contract_terms(files["contract_terms"])
    start = date.fromisoformat(prep["start_date"])
    end = date.fromisoformat(prep["end_date"])
    from prism.core.research_calendar import special_policy

    grids = expected_sessions(start, end)
    active_special = {d: v for d, v in special_policy().items() if d in grids}
    if prep.get("special_sessions", {}) != active_special:
        raise ValueError("Prepared research session policy changed")
    if not grids or list(grids) != prep["expected_sessions"]:
        raise ValueError("Invalid prepared session calendar")
    contracts = session_contracts(registry, terms, grids)

    with duckdb.connect(str(files["database"]), read_only=True) as db:
        columns = ("oi", "iv")
        extra_sql = ""
        if (prep.get("research_selector") or {}).get("kind") == "recorded_delta":
            available = {row[0] for row in db.execute("DESCRIBE opt_rolling_1m").fetchall()}
            if not {"delta", "delta_ts"} <= available:
                raise ValueError("Recorded delta and observation time are unavailable in this dataset")
            columns += ("delta", "delta_ts")
            extra_sql = ", delta, delta_ts"
        for day, grid in grids.items():
            spot = db.execute(
                "SELECT ts, open, high, low, close, volume FROM index_1m "
                "WHERE underlying='NIFTY' AND ts>=? AND ts<? ORDER BY ts",
                [grid.start, grid.stop],
            ).df()
            if (
                spot.ts.tolist() != list(grid)
                or spot[["open", "high", "low", "close"]].isna().any().any()
            ):
                raise ValueError(f"Missing or duplicate spot candles {day}")

            if day not in contracts:
                raise ValueError(f"Missing verified contract terms {day}")
            expiry, step, flag = contracts[day]
            raw = db.execute(
                "SELECT underlying, expiry_flag, expiry_code, rel_strike, opt_type, ts, "
                f"strike, spot, open, high, low, close, volume, iv, oi{extra_sql} FROM opt_rolling_1m "
                "WHERE underlying='NIFTY' AND expiry_code=1 AND expiry_flag=? "
                "AND ts>=? AND ts<? ORDER BY ts",
                [flag, grid.start, grid.stop],
            ).df()
            options, _ = build_verified_option_view(
                raw,
                spot,
                expiry_registry=registry,
                contract_terms=terms,
                extra_columns=columns,
            )
            bars = (
                spot[["open", "high", "low", "close", "volume"]]
                .astype(float)
                .fillna({"volume": 0})
            )
            for o, h, low, c, v in bars.itertuples(index=False, name=None):
                if (
                    not all(map(math.isfinite, (o, h, low, c, v)))
                    or v < 0
                    or low <= 0
                    or low > min(o, c)
                    or h < max(o, c)
                ):
                    raise ValueError(f"Invalid NIFTY candle {day}")
            bars["ts"] = spot.ts
            yield prep, day, expiry, step, bars, options, len(spot)


def _record(fn):
    def read(self, *args, **kwargs):
        value = fn(self, *args, **kwargs)
        if self.reads is not None:
            result = value
            if isinstance(value, pd.DataFrame):
                split = value.astype(object).where(value.notna(), None).to_dict("split")
                split["index"] = [stamp.isoformat() for stamp in value.index]
                result = dict(
                    __frame__=json.dumps(split, allow_nan=False),
                    dtypes=value.dtypes.astype(str).to_dict(),
                    freq=value.index.freqstr,
                    unit=value.index.unit,
                )
            self.reads.append(
                json.loads(
                    json.dumps(
                        dict(
                            method=fn.__name__, args=args, kwargs=kwargs, result=result
                        ),
                        allow_nan=False,
                    )
                )
            )
        return value

    return read


class _Client:
    reads = pos = None

    def __init__(self, approximation):
        self.approximation = approximation
        self.runs = []

    def session(self, expiry, step, options):
        self.expiry = date.fromisoformat(expiry).strftime("%d%b%y").upper()
        self.step = step
        self.chain = {}
        self.by_symbol = {}
        iv = pd.to_numeric(options.iv, errors="coerce")
        options = options.assign(iv=iv.where((iv > 0) & (iv < math.inf)))
        for bar in options.itertuples(index=False):
            key = (int(bar.strike), bar.opt_type)
            self.chain.setdefault(bar.ts, {})[key] = bar
            self.by_symbol.setdefault(self.symbol(key), []).append(bar)

    def symbol(self, key):
        return f"NIFTY{self.expiry}{key[0]}{key[1]}"

    @_record
    def history(
        self,
        symbol="NIFTY",
        exchange="NSE_INDEX",
        interval="1m",
        start_date=None,
        end_date=None,
        source="api",
    ):
        if not re.fullmatch(r"[1-9]\d*m", interval):
            raise ValueError("Expected minute interval")
        session_day = pd.Timestamp(int(self.frame.ts.iloc[-1]), unit="s", tz=IST).date().isoformat()
        check_session_dates(session_day, start_date, end_date)
        if (symbol, exchange) == ("NIFTY", "NSE_INDEX"):
            df = self.frame.copy()
        elif exchange == "NFO" and symbol in self.by_symbol:
            df = pd.DataFrame(
                [b._asdict() for b in self.by_symbol[symbol] if b.ts <= self.ts]
            )
            if df.empty:
                raise ValueError(f"No completed candles for {symbol}")
            df = df[["ts", "open", "high", "low", "close", "volume", "oi", "iv"]]
        else:
            raise ValueError(f"Unavailable history {symbol} {exchange}")
        df.index = pd.DatetimeIndex(
            pd.to_datetime(df.pop("ts"), unit="s", utc=True)
        ).tz_convert(IST)
        df.index.name = "timestamp"
        if start_date or end_date:
            df = df.loc[start_date:end_date]
        return resample_minutes(df, interval)

    def _quote(self, bar, symbol=None):
        result = dict(ltp=float(bar.close))
        if symbol is None:
            rows = list(self.frame.itertuples(index=False))
        else:
            rows = [b for b in self.by_symbol[symbol] if b.ts <= self.ts]
        if len(rows) == len(self.frame) and rows[0].ts == self.frame.ts.iat[0]:
            result.update(
                open=float(rows[0].open),
                high=float(max(b.high for b in rows)),
                low=float(min(b.low for b in rows)),
                volume=float(sum(b.volume for b in rows)),
            )
        return result

    @_record
    def quotes(self, symbol, exchange):
        if not self.approximation:
            raise ValueError(
                "Live quotes unavailable. Enable close-price approximation"
            )
        if (symbol, exchange) == ("NIFTY", "NSE_INDEX"):
            return dict(status="success", data=self._quote(self.frame.iloc[-1]))
        for key, b in self.chain.get(self.ts, {}).items():
            if exchange == "NFO" and symbol == self.symbol(key):
                return dict(status="success", data=self._option(key, b))
        raise ValueError(f"Unavailable quote {symbol}")

    def _option(self, key, bar):
        offset = (key[0] - self.atm) // self.step * (1 if key[1] == "CE" else -1)
        label = (
            "ATM" if not offset else ("OTM" if offset > 0 else "ITM") + str(abs(offset))
        )
        return dict(
            self._quote(bar, self.symbol(key)),
            symbol=self.symbol(key),
            label=label,
            lotsize=int(bar.lot_size),
            tick_size=float(bar.tick_size),
            oi=float(bar.oi) if pd.notna(bar.oi) else None,
            iv=float(bar.iv) if pd.notna(bar.iv) else None,
        )

    @_record
    def optionchain(
        self,
        underlying="NIFTY",
        exchange="NSE_INDEX",
        expiry_date=None,
        strike_count=None,
    ):
        if (underlying, exchange) != ("NIFTY", "NSE_INDEX") or expiry_date not in (
            None,
            self.expiry,
        ):
            raise ValueError("Only verified NIFTY near expiry available")
        rows = {}
        for key, b in self.chain.get(self.ts, {}).items():
            strike, side = key
            if (
                strike_count is None
                or abs(strike - self.atm) <= self.step * strike_count
            ):
                rows.setdefault(strike, dict(strike=strike, ce=None, pe=None))[
                    side.lower()
                ] = self._option(key, b)
        if not rows:
            raise ValueError(f"No observed option chain at {self.ts}")
        return dict(
            status="success",
            underlying=underlying,
            expiry_date=self.expiry,
            atm_strike=self.atm,
            underlying_ltp=self.close,
            chain=[rows[k] for k in sorted(rows)],
        )

    @_record
    def positionbook(self):
        p = self.pos
        positions = []
        if p:
            positions.append(
                dict(
                    symbol=self.symbol(p.key),
                    exchange="NFO",
                    product="MIS",
                    quantity=p.qty,
                    average_price=p.entry,
                    ltp=p.last,
                    pnl=round((p.last - p.entry) * p.qty, 2),
                )
            )
        return dict(status="success", data=positions)

    @_record
    def funds(self):
        return dict(status="success", data=dict(availablecash=self.cash))

    def _runs(self, strategy_id):
        if strategy_id not in ("CE", "PE", None):
            raise ValueError("Expected CE or PE strategy alias")
        return [
            dict(r)
            for r in reversed(self.runs)
            if strategy_id is None or strategy_id == r["side"]
        ]

    @_record
    def strategyruns(self, strategy_id=None, limit=100):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Expected limit from 1 to 500")
        return dict(status="success", data=self._runs(strategy_id)[:limit])

    @_record
    def strategystatus(self, strategy_id=None):
        active = next((r for r in self._runs(strategy_id) if not r["stopped_at"]), None)
        return dict(
            status="success",
            data=dict(
                status="running" if active else "stopped",
                current_run_id=active["id"] if active else None,
            ),
            run=active,
        )


@dataclass
class _Position:
    key: tuple
    ts: int
    entry: float
    qty: int
    tick: float
    last: float
    peak: float
    entry_fee: float = 0.0

    def floor(self, rms):
        unit = self.entry / 100
        stop = self.entry - unit * rms["stop_loss_pct"]
        levels = [
            (stop, "stop_loss"),
            (self.entry - rms["overall_stop_loss"] / self.qty, "overall_stop_loss"),
        ]
        x, y = rms["trail_x"] * unit, rms["trail_y"] * unit
        gain = self.peak - self.entry
        if x and gain >= x:
            trail = stop + math.floor(gain / x + 1e-10) * y if y else self.peak - x
            levels.append((min(trail, self.peak), "trailing_stop"))
        lock = rms["lock_profit"]
        if lock and gain * self.qty >= lock["if_profit_reaches"]:
            floor = self.entry + lock["lock_profit"] / self.qty
            if lock["mode"] == "lock_and_trail":
                floor = max(floor, self.peak - lock["trail_step"] / self.qty)
            levels.append((floor, "lock_profit"))
        return max(levels)

    def evaluate(self, bar, rms, high_first, scheduled):
        if scheduled:
            return bar.open, "scheduled"
        extremes = (bar.high, bar.low) if high_first else (bar.low, bar.high)
        target = self.entry + self.entry * rms["target_pct"] / 100
        unit = self.entry / 100
        stop = self.entry - unit * rms["stop_loss_pct"]
        x, y = rms["trail_x"] * unit, rms["trail_y"] * unit

        # Evaluate candle open as a point to preserve genuine opening gaps.
        self.peak = max(self.peak, bar.open)
        floor, reason = self.floor(rms)
        if bar.open <= floor:
            return bar.open, reason
        if bar.open >= target:
            return target, "target"
        self.last = bar.open

        prev = bar.open
        for nxt in (*extremes, bar.close):
            if nxt < prev:
                floor, reason = self.floor(rms)
                if nxt <= floor:
                    return floor, reason
                self.last = nxt
            elif nxt > prev:
                events = []
                if x and y > x:
                    # Earliest stepped-trail boundary at or after peak where stop + k*y >= entry + k*x.
                    k_catch = max(1, math.ceil((self.entry - stop) / (y - x) - 1e-10))
                    k_next = max(1, math.floor((self.peak - self.entry) / x + 1e-10) + 1)
                    s_star = self.entry + max(k_catch, k_next) * x
                    if self.peak < s_star <= nxt:
                        events.append((s_star, 0, "trailing_stop"))
                if self.peak < target <= nxt:
                    events.append((target, 1, "target"))
                if events:
                    hit_price, _, hit_reason = min(events)
                    self.peak = max(self.peak, hit_price)
                    self.last = hit_price
                    return hit_price, hit_reason
                self.peak = max(self.peak, nxt)
                self.last = nxt
            prev = nxt
        return None


def _execution_summary(
    replay_mode: str,
    initial_capital: float,
    total_signals: int,
    filled_entries: int,
    rejected_entries: list[dict],
    deployments: list[tuple[float, float]],
) -> dict:
    rejected = len(rejected_entries)
    attempted = filled_entries + rejected
    deployed_vals = [d for d, _ in deployments]
    cash_utils = [100.0 * d / avail for d, avail in deployments if avail > 0]
    peak_deployed = round(max(deployed_vals), 2) if deployed_vals else 0.0
    avg_deployed = round(sum(deployed_vals) / len(deployed_vals), 2) if deployed_vals else 0.0
    return dict(
        mode=replay_mode,
        total_signals=total_signals,
        attempted_entries=attempted,
        filled_entries=filled_entries,
        rejected_entries=rejected,
        entry_acceptance_pct=round(100.0 * filled_entries / attempted, 2) if attempted else None,
        peak_deployed_capital=peak_deployed,
        avg_deployed_capital=avg_deployed,
        max_utilization_pct=round(100.0 * peak_deployed / initial_capital, 2) if initial_capital > 0 else None,
        avg_utilization_pct=round(100.0 * avg_deployed / initial_capital, 2) if initial_capital > 0 else None,
        max_cash_utilization_pct=round(max(cash_utils), 2) if cash_utils else None,
        max_required_capital=round(max(r["required_capital"] for r in rejected_entries), 2) if rejected_entries else None,
        min_available_capital_on_reject=round(min(r["available_capital"] for r in rejected_entries), 2) if rejected_entries else None,
        max_shortfall=round(max(r["shortfall"] for r in rejected_entries), 2) if rejected_entries else None,
    )


def _simulate(source, rms, data, high_first, approximation, cash):
    prep, day, expiry, step, bars, options, count = data
    override = prep.get("special_sessions", {}).get(day)
    if override:
        rms = rms | override
        grid = expected_sessions(date.fromisoformat(day), date.fromisoformat(day))[day]
        validate_cutoffs(rms["exit_at"], rms["square_off_cutoff"], entry_until=rms["entry_until"], session_grid=grid)
    client = _Client(approximation)
    client.cash = cash
    client.session(expiry, step, options)
    runtime = Runtime(source, client)
    execution = prep["execution"]
    slip = execution.get("slippage_ticks", 2)
    replay_mode = validate_replay_mode(execution.get("replay_mode", "strict"))
    brokerage = costs.flat(execution.get("brokerage_per_order", 20))
    strike = rms["strike"]
    offset = (
        0
        if strike == "ATM"
        else int(strike[3:]) * (-1 if strike.startswith("I") else 1)
    )
    pending = None
    decision_ts = None
    entry_delay = validate_entry_delay(execution.get("research_entry_delay", 0))
    reserve = rms.get("fee_reserve", 100) + rms.get("slippage_reserve", 0)
    loss = 0
    decisions, trades, steps, rejected_entries, deployments = [], [], [], [], []
    for i in range(len(bars) - count, len(bars)):
        ts = int(bars.ts.iat[i])
        clock = ts_to_ist_time(ts).strftime("%H:%M")
        p = client.pos
        if pending and entry_delay and clock >= rms["exit_at"]:
            pending = None
        if p or (pending and ts >= decision_ts + (1 + entry_delay) * 60):
            key = p.key if p else pending
            b = client.chain.get(ts, {}).get(key)
            if b is None:
                raise ValueError(
                    f"Missing observed option candle for {client.symbol(key)} at {day} {clock}"
                )
            rejected_now = False
            if pending:
                tick = float(b.tick_size)
                entry = option_fill_price(b.open, tick, slip, buy=True)
                qty = int(b.lot_size) * rms["lots"]
                entry_fee = option_entry_cost(entry, qty, trade_date=day, brokerage=brokerage)
                required_capital = round(entry * qty + entry_fee, 2)
                available_capital = round(client.cash, 2)
                if required_capital > available_capital:
                    if replay_mode == "strict":
                        raise ValueError(
                            f"Insufficient capital for {client.symbol(key)} at {day} {clock}"
                        )
                    rejected_entries.append(
                        dict(
                            decision_ts=decision_ts,
                            ts=ts,
                            session_date=day,
                            time_ist=clock,
                            symbol=client.symbol(key),
                            side=key[1],
                            strike=key[0],
                            expiry=expiry,
                            qty=qty,
                            entry_price=entry,
                            required_capital=required_capital,
                            available_capital=available_capital,
                            shortfall=round(required_capital - available_capital, 2),
                            reason="insufficient_capital",
                        )
                    )
                    pending = None
                    rejected_now = True
                else:
                    deployments.append((required_capital, available_capital))
                    client.cash -= entry * qty + entry_fee
                    client.pos = p = _Position(key, ts, entry, qty, tick, entry, entry, entry_fee)
                    pending = None
                    client.runs.append(
                        dict(
                            id=len(client.runs) + 1,
                            mode="sandbox",
                            side=key[1],
                            started_at=pd.Timestamp(ts, unit="s", tz=IST).isoformat(),
                            stopped_at=None,
                            pnl_realized=0,
                        )
                    )
            if not rejected_now:
                fill = p.evaluate(b, rms, high_first, clock >= rms["exit_at"])
                if fill:
                    price, reason = fill
                    exit_price = option_fill_price(price, p.tick, slip, buy=False)
                    fees = option_round_trip_cost_breakdown(
                        p.entry, exit_price, p.qty, trade_date=day, brokerage=brokerage
                    )
                    gross = round((exit_price - p.entry) * p.qty, 2)
                    fee = round(float(fees["total"]), 2)
                    net = round(gross - fee, 2)
                    trades.append(
                        dict(
                            decision_ts=decision_ts,
                            entry_ts=p.ts,
                            exit_ts=ts,
                            side=key[1],
                            strike=key[0],
                            expiry=expiry,
                            qty=p.qty,
                            entry_price=p.entry,
                            exit_price=exit_price,
                            gross_pnl=gross,
                            costs=fee,
                            net_pnl=net,
                            reason=reason,
                        )
                    )
                    client.cash += p.entry * p.qty + p.entry_fee + net
                    loss += max(0, -gross) + reserve
                    client.runs[-1].update(
                        stopped_at=pd.Timestamp(ts + 60, unit="s", tz=IST).isoformat(),
                        pnl_realized=gross,
                    )
                    client.pos = None
        client.ts = ts
        client.frame = bars.iloc[: i + 1]
        client.close = float(bars.close.iat[i])
        client.atm = resolve_option_strike(client.close, step, "CE", 0)
        client.reads = None if high_first else []
        side = runtime.step(ts, client.frame)
        if not high_first:
            steps.append(dict(ts=ts, reads=client.reads))
        if side:
            decisions.append(dict(ts=ts, side=side))
            scheduled_ts = ts + (1 + entry_delay) * 60
            if (
                not client.pos
                and not pending
                and ts_to_ist_date(scheduled_ts) == day
                and ts_to_ist_time(scheduled_ts).strftime("%H:%M") < rms["entry_until"]
                and len(client.runs) < rms["max_trades_per_day"]
                and loss + reserve + rms["overall_stop_loss"] <= rms["max_daily_loss"]
            ):
                decision_ts = ts
                if selector := prep.get("research_selector"):
                    from prism.backtest.selection import research_strike

                    pending = research_strike(selector, client.chain.get(ts, {}), ts,
                                              client.close, client.atm, step, side, expiry)
                else:
                    pending = resolve_option_strike(client.close, step, side, offset), side
    if client.pos or pending:
        raise ValueError(f"Unresolved exposure {day}")
    tape = dict(bars=bars.to_dict("records"), steps=steps)
    return decisions, trades, tape, round(client.cash, 2), rejected_entries, deployments


def replay(source: str, prepared: Path, rms: dict, *, approximation=False, tape_sink=None):
    decisions, trades, tape, other = [], [], [], []
    rejected_entries, alt_rejected, deployments = [], [], []
    changed_signals = []
    cash = alt_cash = initial_capital = None
    replay_mode = "strict"
    for data in _sessions(Path(prepared)):
        if cash is None:
            initial_capital = cash = alt_cash = float(data[0]["capital"])
            replay_mode = validate_replay_mode(data[0]["execution"].get("replay_mode", "strict"))
        signals, fills, session, cash, rej, dep = _simulate(
            source, rms, data, False, approximation, cash
        )
        alt_signals, alt, _, alt_cash, alt_rej, _ = _simulate(
            source, rms, data, True, approximation, alt_cash
        )
        primary = {s["ts"]: s["side"] for s in signals}
        alternate = {s["ts"]: s["side"] for s in alt_signals}
        changed_signals.extend(
            ts
            for ts in sorted(primary.keys() | alternate.keys())
            if primary.get(ts) != alternate.get(ts)
        )
        decisions.extend(signals)
        trades.extend(fills)
        rejected_entries.extend(rej)
        alt_rejected.extend(alt_rej)
        deployments.extend(dep)
        if tape_sink is None:
            tape.append(session)
        else:
            tape_sink(session)
        other.extend(alt)
    net = round(sum(t["net_pnl"] for t in trades), 2)
    entries = {t["entry_ts"]: t for t in trades}
    alternate_entries = {t["entry_ts"]: t for t in other}
    affected = [
        ts
        for ts in sorted(entries.keys() | alternate_entries.keys())
        if entries.get(ts) != alternate_entries.get(ts)
    ]
    alternative = round(sum(t["net_pnl"] for t in other), 2)
    warnings = []
    if approximation:
        warnings.append("Quotes approximated by completed candle closes")
    if rms.get("trail_y", 0) > rms.get("trail_x", 0):
        warnings.append(
            "trail_y exceeds trail_x; trailing stop may clamp to the peak and exit immediately"
        )
    if replay_mode == "rms_simulation" and rejected_entries:
        noun = "entry" if len(rejected_entries) == 1 else "entries"
        warnings.append(f"RMS simulation rejected {len(rejected_entries)} unaffordable {noun}")
    execution_summary = _execution_summary(
        replay_mode,
        initial_capital or 0.0,
        len(decisions),
        len(trades),
        rejected_entries,
        deployments,
    )
    return dict(
        decisions=decisions,
        trades=trades,
        tape=tape,
        net_pnl=net,
        warnings=warnings,
        replay_mode=replay_mode,
        rejected_entries=rejected_entries,
        execution_summary=execution_summary,
        sensitivity=dict(
            net_pnl=alternative,
            delta=round(alternative - net, 2),
            trades=len(other),
            rejected_entries=len(alt_rejected),
            path="open-high-low-close",
            primary_path="open-low-high-close",
            affected_entries=affected,
            changed_signals=changed_signals,
        ),
    )
