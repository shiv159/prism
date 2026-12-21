"""OpenAlgo WebSocket feed normalization, JSONL session recording, and reconnect bridge.

Routes normalized market observations to sandbox-only single-strategy PaperEngine.
Never toggles execution mode.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from time import time
from datetime import datetime
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from prism.live.bar_builder import MinuteBarBuilder
from prism.live.oa import normalize_ws_tick

if TYPE_CHECKING:
    from prism.live.paper_runner import PaperEngine


def _optional_float(container: dict, *keys: str) -> float | None:
    for key in keys:
        val = container.get(key)
        if val is not None:
            return float(val)
    return None


def _extract_depth_best(container: dict) -> tuple[float | None, float | None]:
    """Extract best valid bid/ask from unordered nested depth.buy / depth.sell levels."""
    import math

    depth = container.get("depth")
    if not isinstance(depth, dict):
        return None, None

    best_bid: float | None = None
    for level in depth.get("buy") or ():
        if not isinstance(level, dict):
            continue
        try:
            px = float(level["price"])
            qty = float(level.get("quantity", level.get("qty", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(px) and math.isfinite(qty) and px > 0.0 and qty > 0.0:
            best_bid = px if best_bid is None else max(best_bid, px)

    best_ask: float | None = None
    for level in depth.get("sell") or ():
        if not isinstance(level, dict):
            continue
        try:
            px = float(level["price"])
            qty = float(level.get("quantity", level.get("qty", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(px) and math.isfinite(qty) and px > 0.0 and qty > 0.0:
            best_ask = px if best_ask is None else min(best_ask, px)

    return best_bid, best_ask


@dataclass(frozen=True)
class FeedEvent:
    kind: str  # "tick" | "quote"
    symbol: str
    exchange: str
    ts: float
    receipt_ts: float
    ltp: float
    bid: float | None = None
    ask: float | None = None
    volume: float = 0.0
    origin: str = "unknown"


def parse_openalgo_message(
    msg: dict,
    *,
    receipt_ts: float | None = None,
    verified_origin: str = "unknown",
    max_future_skew_s: float = 2.0,
) -> FeedEvent:
    """Normalize an OpenAlgo WS LTP, Quote, or Depth message while preserving receipt time.

    Rejects crossed books and future event timestamps. Never trusts a payload-claimed origin.
    """
    base = normalize_ws_tick(msg)
    inner = msg.get("data") if isinstance(msg.get("data"), dict) else msg
    bid = _optional_float(inner, "bid", "best_bid", "bid_price")
    if bid is None:
        bid = _optional_float(msg, "bid", "best_bid", "bid_price")
    ask = _optional_float(inner, "ask", "best_ask", "ask_price")
    if ask is None:
        ask = _optional_float(msg, "ask", "best_ask", "ask_price")
    if bid is None or ask is None:
        d_bid, d_ask = _extract_depth_best(inner)
        if d_bid is None and d_ask is None:
            d_bid, d_ask = _extract_depth_best(msg)
        if bid is None:
            bid = d_bid
        if ask is None:
            ask = d_ask
    if bid is not None and ask is not None and bid > ask:
        raise ValueError(f"Crossed quote book for {base['symbol']}: bid={bid} > ask={ask}")

    vol = _optional_float(inner, "volume", "vol")
    if vol is None:
        vol = _optional_float(msg, "volume", "vol")
    r_ts = float(base["ts"]) if receipt_ts is None else float(receipt_ts)
    if float(base["ts"]) > r_ts + float(max_future_skew_s):
        raise ValueError(
            f"Future tick timestamp for {base['symbol']}: ts={base['ts']} > receipt_ts={r_ts}"
        )
    # Origin strictly comes from the trusted adapter argument, never from untrusted payload text.
    safe_origin = str(verified_origin).strip().lower()
    if safe_origin not in ("genuine", "simulated", "fixture", "unknown"):
        safe_origin = "unknown"
    return FeedEvent(
        kind="quote" if (bid is not None or ask is not None) else "tick",
        symbol=str(base["symbol"]).upper(),
        exchange=str(base["exchange"]).upper(),
        ts=float(base["ts"]),
        receipt_ts=r_ts,
        ltp=float(base["ltp"]),
        bid=bid,
        ask=ask,
        volume=0.0 if vol is None else float(vol),
        origin=safe_origin,
    )


class SessionRecorder:
    """Append-only JSONL recorder capturing normalized market feed events."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", encoding="utf-8")
        self.records_written = 0

    def record(self, payload: dict[str, Any]) -> None:
        self._fh.write(json.dumps(payload, sort_keys=True, default=str) + "\n")
        self._fh.flush()
        self.records_written += 1

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "SessionRecorder":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class OpenAlgoFeedBridge:
    """Bridge normalized WS messages into sandbox-only single-strategy PaperEngine."""

    def __init__(
        self,
        *,
        spot_symbol: str,
        engine: PaperEngine,
        recorder: SessionRecorder | None = None,
    ) -> None:
        self.spot_symbol = str(spot_symbol).upper()
        self.engine = engine
        self.recorder = recorder
        self._spot_builder = MinuteBarBuilder()
        self._opt_builder = MinuteBarBuilder()
        self._opening_quotes = {}
        self._pending_opt_bars: dict[int, dict[str, dict[str, Any]]] = {}
        self._latest_quotes: dict[str, dict[str, float]] = {}
        self._buffering = False
        self._buffered_events: list[FeedEvent] = []

    def begin_backfill(self) -> None:
        """Pause live bar dispatch and buffer incoming ticks during startup or reconnect."""
        self._buffering = True

    def finish_backfill(
        self, spot_bars: list[dict], *, now_ts: float
    ) -> dict[str, Any]:
        """Merge completed session history, advance watermark, and drain buffered live ticks."""
        report = self.engine.backfill_spot(spot_bars, now_ts=now_ts)
        self._spot_builder.apply_backfill(self.spot_symbol, spot_bars, now_ts=now_ts)

        if self.recorder:
            self.recorder.record(
                dict(backfill=spot_bars, underlying=self.spot_symbol, now_ts=now_ts)
            )
        buffered = list(self._buffered_events)
        self._buffered_events.clear()
        self._buffering = False
        for ev in sorted(buffered, key=lambda e: e.ts):
            self._dispatch_event(replace(ev, receipt_ts=max(ev.receipt_ts, now_ts)))
        return report

    def handle_message(
        self, msg: dict, *, receipt_ts: float | None = None
    ) -> list[dict[str, Any]]:
        """Normalize one OpenAlgo WS message and dispatch (or buffer during backfill)."""
        if receipt_ts is None:
            receipt_ts = time()
        ev = parse_openalgo_message(msg, receipt_ts=receipt_ts)
        if self._buffering:
            self._buffered_events.append(ev)
            return []
        return self._dispatch_event(ev)

    def _store_options(self, closed_opts):
        for bar in closed_opts:
            self._pending_opt_bars.setdefault(bar.ts, {})[bar.symbol] = {
                "ts": bar.ts,
                "first_tick_ts": bar.first_receipt_ts,
                "opening_quote": self._opening_quotes.pop((bar.symbol, bar.ts), None),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "fill_source": "REAL",
                "estimated": False,
            }

    def _dispatch_event(self, ev: FeedEvent) -> list[dict[str, Any]]:
        if ev.symbol != self.spot_symbol:
            if ev.bid is not None and ev.ask is not None:
                self._latest_quotes[ev.symbol] = {
                    "bid": ev.bid,
                    "ask": ev.ask,
                    "ltp": ev.ltp,
                    "quote_ts": ev.ts,
                    "receipt_ts": ev.receipt_ts,
                }
                self.engine.on_option_quote(
                    ev.symbol,
                    bid=ev.bid,
                    ask=ev.ask,
                    ltp=ev.ltp,
                    quote_ts=ev.ts,
                    receipt_ts=ev.receipt_ts,
                )
            minute = int(ev.ts) // 60 * 60
            self._opening_quotes.setdefault(
                (ev.symbol, minute), self._latest_quotes.get(ev.symbol)
            )
            closed_opts = self._opt_builder.on_tick(
                ev.symbol, ev.ltp, ev.ts, volume=ev.volume, receipt_ts=ev.receipt_ts
            )
            self._store_options(closed_opts)
            return []

        closed_spots = self._spot_builder.on_tick(
            ev.symbol, ev.ltp, ev.ts, volume=ev.volume, receipt_ts=ev.receipt_ts
        )
        outcomes: list[dict[str, Any]] = []
        for sbar in closed_spots:
            self._store_options(self._opt_builder.close_through(sbar.ts))
            opt_bars = self._pending_opt_bars.pop(sbar.ts, {})
            for old in list(self._pending_opt_bars):
                if old < sbar.ts:
                    del self._pending_opt_bars[old]
            spot_payload = {
                "ts": sbar.ts,
                "open": sbar.open,
                "high": sbar.high,
                "low": sbar.low,
                "close": sbar.close,
                "volume": sbar.volume,
                "source": "live",
            }
            if self.recorder is not None:
                self.recorder.record(
                    {
                        "underlying": self.spot_symbol,
                        "spot": spot_payload,
                        "options": opt_bars,
                        "quotes": dict(self._latest_quotes),
                        "now_ts": ev.receipt_ts,
                    }
                )
            res = self.engine.on_spot_bar(spot_payload, now_ts=ev.receipt_ts)
            outcomes.append(res)
        return outcomes

    def check_deadline(self, session_date: str, *, now_ist: datetime) -> dict[str, Any]:
        """Run deadline enforcement independently of incoming market ticks."""
        return self.engine.tick_deadline(session_date, now_ist=now_ist)
