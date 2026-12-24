"""Single-strategy guarded OpenAlgo Analyzer execution loop.

Strictly sandbox-only (refuses non-sandbox dispatchers, has zero live switches).
Pairs MinuteBarBuilder + shared pure decision rules + DirectDispatcher.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any

from prism.core.decisions import (
    entry_block,
    MAX_ENTRY_UNTIL,
    MINUTE_SECONDS,
    LockedContract,
    SpotSignal,
    evaluate_exit_trigger,
    is_entry_window_open,
    parse_hhmm,
    ts_to_ist_date,
    validate_cutoffs,
)
from prism.live.bar_builder import CompletedBar, MinuteBarBuilder
from prism.live.direct_runner import DirectDispatcher, OrderRequest


def _round_to_tick(value: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    units = (value / tick).to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN)
    return max(tick, units * tick)


class PaperEngine:
    """One exact-symbol strategy running through sandbox-only DirectDispatcher."""

    def __init__(
        self,
        strategy: Any,
        dispatcher: DirectDispatcher,
        *,
        expiry: date,
        lot_size: int,
        tick_size: Decimal = Decimal("0.05"),
        max_quote_age_s: float = 5.0,
        limit_slippage_ticks: int = 2,
        emergency_stop_pct: float = 0.25,
        quote_provider=None,
    ) -> None:
        if dispatcher.env != "sandbox" or dispatcher.gateway.expected_mode != "sandbox":
            raise PermissionError("PaperEngine strictly permits sandbox mode only")
        if not (0.0 < emergency_stop_pct < 1.0):
            raise ValueError("emergency_stop_pct must be in (0, 1)")

        t_exit, t_cutoff = validate_cutoffs(
            strategy.exit_at, strategy.square_off_cutoff
        )
        raw_entry = getattr(strategy, "entry_until", None)
        self._entry_until = (
            min(parse_hhmm(str(raw_entry), "entry_until"), t_exit, MAX_ENTRY_UNTIL)
            if raw_entry is not None
            else min(t_exit, MAX_ENTRY_UNTIL)
        )
        self._exit_at = t_exit
        self._cutoff_at = t_cutoff
        self.strategy = strategy
        self.dispatcher = dispatcher
        self.owner = str(strategy.name)
        self.expiry = expiry
        self.lot_size = int(lot_size)
        self.tick_size = tick_size
        self.max_quote_age_s = float(max_quote_age_s)
        self.limit_slippage_ticks = int(limit_slippage_ticks)
        self.emergency_stop_pct = float(emergency_stop_pct)
        self.quote_provider = quote_provider

        self._bar_builder = MinuteBarBuilder()
        self._quotes: dict[str, dict[str, Any]] = {}
        self._last_processed_ts: int | None = None
        self._active_contract: LockedContract | None = None
        self._active_signal: SpotSignal | None = None
        self._active_entry_price: Decimal | None = None
        self._loss_halted = False
        self._session = None
        self.events: list[dict[str, Any]] = []

    def start(self, session_date: str) -> dict:
        """Verify sandbox mode and reconcile persisted state before accepting new entries."""
        self.dispatcher.gateway.require_mode()
        rec = self.dispatcher.reconcile(session_date)
        d = self.dispatcher
        key = (d.env, d.account, session_date)
        if d.ledger.all_open_positions(*key) or d.ledger.all_active_orders(*key):
            rec = dict(rec, ok=False, reason="recovery_required")
        self._session = session_date if rec["ok"] else None
        self.events.append(
            {"event": "start", "session_date": session_date, "reconcile_ok": rec["ok"]}
        )
        return rec

    def backfill_spot(self, bars: list[dict], *, now_ts: float) -> dict:
        """Load completed bars since session open without firing old historical signals."""
        report = self._bar_builder.apply_backfill(
            self.strategy.underlying, bars, now_ts=now_ts
        )
        wm = report.get("live_watermark_ts")
        if wm is not None:
            self._last_processed_ts = max(self._last_processed_ts or -1, int(wm))
        return report

    def on_option_quote(
        self,
        symbol: str,
        *,
        bid: float,
        ask: float,
        ltp: float,
        quote_ts: float,
        receipt_ts: float | None = None,
    ) -> None:
        self._quotes[symbol.upper()] = {
            "bid": Decimal(str(bid)),
            "ask": Decimal(str(ask)),
            "ltp": Decimal(str(ltp)),
            "quote_ts": float(quote_ts),
            "receipt_ts": float(quote_ts if receipt_ts is None else receipt_ts),
        }

    def _fresh_quote(self, symbol: str, now_ts: float) -> dict[str, Any] | None:
        q = self._quotes.get(symbol.upper())
        if q is None:
            return None
        if (
            not 0 <= float(now_ts) - q["quote_ts"] <= self.max_quote_age_s
            or not 0 <= float(now_ts) - q["receipt_ts"] <= self.max_quote_age_s
            or not (q["bid"].is_finite() and q["ask"].is_finite() and 0 < q["bid"] <= q["ask"])
        ):
            return None
        return q

    def _refresh_quote(self, symbol: str, now_ts: float) -> None:
        if self.quote_provider is None:
            return
        quote = self.quote_provider(symbol, now_ts)
        if quote is not None:
            self.on_option_quote(
                symbol,
                bid=float(quote["bid"]),
                ask=float(quote["ask"]),
                ltp=float(quote["ltp"]),
                quote_ts=float(quote.get("quote_ts", now_ts)),
                receipt_ts=float(quote.get("receipt_ts", now_ts)),
            )

    def _marks_and_timestamps(
        self, now_ts: float
    ) -> tuple[dict[str, Decimal], dict[str, float]]:
        marks: dict[str, Decimal] = {}
        ts_map: dict[str, float] = {}
        for sym in self._quotes:
            q = self._fresh_quote(sym, now_ts)
            if q is None:
                continue
            px = q["bid"]
            if px.is_finite() and px > Decimal("0"):
                marks[sym] = _round_to_tick(px, self.tick_size, up=False)
                ts_map[sym] = float(q["quote_ts"])
        return marks, ts_map

    def _bounded_buy_limit(self, ask: Decimal) -> Decimal:
        bumped = ask + self.tick_size * Decimal(self.limit_slippage_ticks)
        return _round_to_tick(bumped, self.tick_size, up=True)

    def _bounded_sell_limit(self, bid: Decimal) -> Decimal:
        lowered = bid - self.tick_size * Decimal(self.limit_slippage_ticks)
        return _round_to_tick(lowered, self.tick_size, up=False)

    def _emergency_stop_prices(self, entry_px: Decimal) -> tuple[Decimal, Decimal]:
        trig = _round_to_tick(
            entry_px * Decimal(str(1.0 - self.emergency_stop_pct)),
            self.tick_size,
            up=False,
        )
        lim = _round_to_tick(
            max(self.tick_size, trig - self.tick_size * Decimal(2)),
            self.tick_size,
            up=False,
        )
        return trig, lim

    def _fill_price(self, session_date):
        d = self.dispatcher
        positions = d.ledger.all_open_positions(d.env, d.account, session_date)
        c = self._active_contract
        return positions[(self.owner, c.symbol, c.exchange, c.product)][1]

    def on_spot_bar(self, bar: CompletedBar | dict, *, now_ts: float) -> dict:
        """Process one completed Spot 1m bar and dispatch strictly sandbox Direct actions."""
        if isinstance(bar, CompletedBar):
            b = {
                "ts": int(bar.ts),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
                "source": bar.source,
            }
        else:
            b = {
                "ts": int(bar["ts"]),
                "open": float(bar["open"]),
                "high": float(bar["high"]),
                "low": float(bar["low"]),
                "close": float(bar["close"]),
                "volume": float(bar.get("volume", 0.0)),
                "source": str(bar.get("source", "live")),
            }

        ts = b["ts"]
        if ts_to_ist_date(ts) != self._session:
            return {"status": "session_not_ready"}
        if now_ts < ts + MINUTE_SECONDS:
            return {"status": "incomplete_bar"}
        if self._last_processed_ts is not None and ts <= self._last_processed_ts:
            return {"status": "duplicate_bar_ignored", "ts": ts}
        self._last_processed_ts = ts
        self._bar_builder._record_bar(self.strategy.underlying, b)

        session_date = ts_to_ist_date(ts)
        if self._active_contract is not None:
            self._refresh_quote(self._active_contract.symbol, now_ts)
        if self._active_contract and not self.dispatcher.reconcile(session_date)["ok"]:
            return {"status": "reconcile_failed"}
        marks, mark_ts = self._marks_and_timestamps(now_ts)
        risk = self.dispatcher.check_daily_loss(
            session_date,
            marks=marks,
            mark_timestamps=mark_ts,
            now_ts=now_ts,
            max_mark_age_s=self.max_quote_age_s,
        )

        if risk["total"] is not None and risk["total"] <= -getattr(
            self.strategy, "max_daily_loss", float("inf")
        ):
            self._loss_halted = True
        if self._loss_halted and not risk["halted"]:
            risk = dict(risk, halted=True, reason="LOSS_LIMIT")

        # Manage existing locked exposure first.
        if self._active_contract is not None and self._active_signal is not None:
            sym = self._active_contract.symbol
            qty = self.dispatcher.ledger.owner_position(
                self.dispatcher.env,
                self.dispatcher.account,
                self.owner,
                session_date,
                sym,
                self._active_contract.exchange,
                self._active_contract.product,
            )
            if qty <= 0:
                d = self.dispatcher
                if d.ledger.active_orders_for_owner(
                    d.env, d.account, self.owner, session_date, sym, role="ENTRY"
                ):
                    return {"status": "pending_entry"}
                self._active_contract = None
                self._active_signal = None
                self._active_entry_price = None
                return {"status": "flat", "ts": ts}

            self._active_entry_price = self._fill_price(session_date)
            trig = evaluate_exit_trigger(
                self._active_signal,
                bar_ts=ts,
                bar_high=b["high"],
                bar_low=b["low"],
                bar_close=b["close"],
                exit_at=self._exit_at,
                loss_limit_hit=risk["reason"] == "LOSS_LIMIT",
            )
            if trig is not None or risk["halted"]:
                fq = self._fresh_quote(sym, now_ts)
                exit_lim = (
                    self._bounded_sell_limit(fq["bid"]) if fq is not None else None
                )
                res = self.dispatcher.exit_owner(
                    self.owner,
                    session_date,
                    sym,
                    exit_lim,
                    bar_ts=ts + MINUTE_SECONDS,
                    exchange=self._active_contract.exchange,
                    product=self._active_contract.product,
                )
                self.dispatcher.reconcile(session_date)
                return {
                    "status": "exit_attempted",
                    "reason": trig.reason if trig else risk["reason"],
                    "result": res,
                }

            if self._active_entry_price is not None:
                stop_trig, stop_lim = self._emergency_stop_prices(
                    self._active_entry_price
                )
                res = self.dispatcher.sync_stop(
                    self.owner,
                    session_date,
                    sym,
                    stop_trig,
                    stop_lim,
                    bar_ts=ts + MINUTE_SECONDS,
                    exchange=self._active_contract.exchange,
                    product=self._active_contract.product,
                )
                return {"status": "holding", "stop": res}
            return {"status": "holding"}

        if risk["halted"]:
            return {"status": "halted", "reason": risk["reason"]}

        if b["source"] != "history_api" and not self._bar_builder.is_live_emittable(
            ts, symbol=self.strategy.underlying
        ):
            return {"status": "backfill_bar_ignored", "ts": ts}

        entry_ts = ts + MINUTE_SECONDS
        if (
            now_ts - entry_ts > self.max_quote_age_s
            or ts_to_ist_date(int(now_ts)) != session_date
            or not is_entry_window_open(int(now_ts), self._entry_until)
            or not is_entry_window_open(entry_ts, self._entry_until)
        ):
            return {"status": "outside_entry_window", "ts": ts}

        hist_df = self._bar_builder.history_frame(self.strategy.underlying)
        session_df = hist_df.loc[
            [ts_to_ist_date(int(t)) == session_date for t in hist_df["ts"]]
        ].reset_index(drop=True)
        # Fail closed when a rule declares context readiness and required opening bars are missing.
        if hasattr(self.strategy, "evaluate_context"):
            from prism.core.context import build_session_context

            reqs = getattr(self.strategy, "requirements", None)
            prior_n = int(getattr(reqs, "prior_trading_sessions", 0)) if reqs else 0
            ctx = build_session_context(
                hist_df,
                session_date,
                as_of_ts=ts + MINUTE_SECONDS,
                prior_trading_sessions=prior_n,
                strike_step=int(getattr(self.strategy, "step", 50)),
            )
            eval_res = self.strategy.evaluate_context(ctx)
            if not eval_res.ready:
                return {"status": eval_res.reason, "ts": ts}
            sigs = eval_res.signal_list
        else:
            sigs = self.strategy.evaluate_session(session_df)
        matching = [sig for sig in sigs if int(sig.ts) == ts]
        if not matching:
            return {"status": "no_signal", "ts": ts}

        sig = matching[-1]
        d = self.dispatcher
        orders = d.ledger.all_orders(d.env, d.account, session_date)
        count = sum(o["role"] == "ENTRY" for o in orders)
        block = entry_block(
            self.strategy,
            ts,
            entry_ts,
            count,
            risk["total"] if risk["total"] is not None else Decimal("0"),
        )
        if block:
            return {"status": "halted", "reason": block}
        contract = LockedContract(
            underlying=self.strategy.underlying,
            expiry=self.expiry,
            strike=Decimal(str(int(round(float(sig.strike))))),
            opt_type=sig.side,
            lot_size=self.lot_size,
            tick_size=self.tick_size,
            exchange=getattr(self.strategy, "exchange", "NFO"),
        )
        self._refresh_quote(contract.symbol, now_ts)
        fq = self._fresh_quote(contract.symbol, now_ts)
        if fq is None or fq["ask"] <= Decimal("0"):
            return {
                "status": "skipped_stale_or_missing_quote",
                "symbol": contract.symbol,
            }

        buy_lim = self._bounded_buy_limit(fq["ask"])
        req = OrderRequest(
            owner=self.owner,
            session_date=session_date,
            bar_ts=entry_ts,
            underlying=contract.underlying,
            expiry=contract.expiry,
            strike=contract.strike,
            opt_type=contract.opt_type,
            symbol=contract.symbol,
            exchange=contract.exchange,
            product=contract.product,
            pricetype="LIMIT",
            qty=int(self.strategy.lots) * self.lot_size,
            lot_size=self.lot_size,
            tick_size=self.tick_size,
            price=buy_lim,
        )
        entered = self.dispatcher.enter(req)
        if entered["status"] != "sent":
            return entered

        rec = self.dispatcher.reconcile(session_date)
        self._active_contract = contract
        self._active_signal = sig
        self._active_entry_price = buy_lim

        if not rec["ok"]:
            return {"status": "reconcile_failed", "entry": entered}
        filled = self.dispatcher.ledger.owner_position(
            self.dispatcher.env,
            self.dispatcher.account,
            self.owner,
            session_date,
            contract.symbol,
            contract.exchange,
            contract.product,
        )
        stop_result = None
        if filled > 0:
            self._active_entry_price = self._fill_price(session_date)
            stop_trig, stop_lim = self._emergency_stop_prices(self._active_entry_price)
            stop_result = self.dispatcher.sync_stop(
                self.owner,
                session_date,
                contract.symbol,
                stop_trig,
                stop_lim,
                bar_ts=entry_ts,
                exchange=contract.exchange,
                product=contract.product,
            )
        return {
            "status": "entered" if filled else "pending_entry",
            "symbol": contract.symbol,
            "entry": entered,
            "stop": stop_result,
        }

    def tick_deadline(self, session_date: str, *, now_ist: datetime) -> dict:
        """Enforce exit/square-off deadline independently of incoming Spot ticks."""
        self.dispatcher.reconcile(session_date)
        prices = {}
        for symbol in self._quotes:
            quote = self._fresh_quote(symbol, now_ist.timestamp())
            if quote is not None:
                limit = self._bounded_sell_limit(quote["bid"])
                if limit > 0:
                    prices[symbol] = limit
        res = self.dispatcher.enforce_deadline(
            session_date, now_ist=now_ist, prices=prices
        )
        self.dispatcher.reconcile(session_date)
        return res

    def end_of_day_summary(self, session_date: str) -> dict:
        """Reconcile end-of-day account state and block ranking on any unresolved exposure."""
        rec = self.dispatcher.reconcile(session_date)
        unresolved = self.dispatcher.ledger.unresolved_owners(
            self.dispatcher.env, self.dispatcher.account, session_date
        )
        complete = bool(rec["ok"]) and len(unresolved) == 0
        return {
            "status": "COMPLETE" if complete else "INCOMPLETE",
            "reconcile": rec,
            "unresolved_owners": unresolved,
            "live_enabled": False,
        }
