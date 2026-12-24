"""Read-only LTP adapter. The callback records receipt, never trading authority."""

from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime, time
from queue import Empty, Full, Queue
from threading import Event

from prism.core.bars import (
    CompletedBar,
    MinuteBarBuilder,
    normalize_history,
    normalize_ws_tick,
)
from prism.core.context import DataRequirements
from prism.core.decisions import IST


def iter_closed_bars(
    client, requirements: DataRequirements, clock, recorder
) -> Iterator[CompletedBar]:
    """Use the declared feed timestamp for buckets. Require an explicit prior-session calendar."""
    symbol, exchange = requirements.signal_symbol, requirements.signal_exchange
    bucket_clock = getattr(client, "bucket_clock", "adapter_wall")
    if (
        requirements.interval != "1m"
        or set(requirements.required_fields) - {"open", "high", "low", "close"}
        or bucket_clock not in ("adapter_wall", "sdk_timestamp")
    ):
        raise ValueError("unsupported LTP requirements")
    queue = Queue(maxsize=4096)
    overflow = Event()
    builder = MinuteBarBuilder()
    start = clock()
    day = datetime.fromtimestamp(start, IST).date()
    opening = int(datetime.combine(day, time(9, 15), IST).timestamp())
    last = start

    def receive(msg):
        try:
            queue.put_nowait((msg, clock()))
        except Full:
            overflow.set()

    def halt(reason):
        recorder.append(dict(type="halt", reason=reason, available_ts=clock()))

    def history(date, end):
        frame = client.history(
            symbol=symbol,
            exchange=exchange,
            interval="1m",
            start_date=date.isoformat(),
            end_date=date.isoformat(),
        )
        return normalize_history(frame, now_ts=end, symbol=symbol)

    accepted = {}

    def warm(row):
        accepted[row["ts"]] = row
        recorder.append(dict(row, type="bar", warmup=True, available_ts=clock()))

    if (
        client.subscribe_ltp(
            [dict(symbol=symbol, exchange=exchange)], on_data_received=receive
        )
        is False
    ):
        halt("subscription_failed")
        return
    # Connection and authentication may have crossed a minute boundary.
    if bucket_clock == "sdk_timestamp":
        start = clock()
    count = requirements.prior_trading_sessions
    prior = list(client.previous_sessions(day, count)) if count else []
    if (
        len(prior) != count
        or len(set(prior)) != count
        or any(date >= day for date in prior)
    ):
        halt("missing_history")
        return
    expected = opening
    for date in [*sorted(prior), day]:
        first = int(datetime.combine(date, time(9, 15), IST).timestamp())
        end = min(first + 375 * 60, int(start // 60) * 60)
        rows = history(date, end) if end > first else []
        if [r["ts"] for r in rows] != list(range(first, end, 60)):
            halt("missing_history")
            return
        for row in rows:
            warm(row)
        expected = max(first, end)

    while True:
        if hasattr(client, "check"):
            client.check()
        if overflow.is_set():
            halt("overflow")
            return
        try:
            msg, receipt = queue.get(timeout=0.1)
        except Empty:
            if clock() - last >= 180:
                halt("feed_silence")
                return
            continue
        now = clock()
        if msg.get("type") in ("disconnect", "reconnect"):
            halt("reconnect")
            return
        if msg.get("type") == "revision":
            for row in normalize_history(msg["frame"], now_ts=now, symbol=symbol):
                first = accepted.get(row["ts"])
                if first and any(
                    first[k] != row[k] for k in ("open", "high", "low", "close")
                ):
                    recorder.append(
                        dict(row, type="revision", available_ts=now, receipt_ts=receipt)
                    )
            continue
        tick = normalize_ws_tick(msg)
        stamp = tick["ts"]
        if tick["symbol"] != symbol or tick["exchange"] != exchange:
            halt("unexpected_instrument")
            return
        data = msg.get("data") or msg
        recorder.append(
            dict(
                type="tick",
                ts=stamp,
                price=tick["ltp"],
                receipt_ts=receipt,
                adapter_ts=data.get("timestamp", msg.get("timestamp")),
                exchange_ts=data.get("ltt", data.get("last_trade_time")),
                processing_ts=now,
                available_ts=now,
                bucket_clock=bucket_clock,
            )
        )
        if now - last >= 180 or now < receipt or receipt < last:
            halt("stale_input")
            return
        minute = int(stamp // 60) * 60
        if minute < expected:
            continue
        if receipt - last >= 180 or now - stamp > 5 or stamp > receipt + 1:
            halt("stale_input")
            return
        last = receipt
        if minute >= opening + 375 * 60:
            recorder.append(dict(type="session_end", available_ts=now))
            return
        if expected < start and minute > expected:
            recovered = [r for r in history(day, receipt) if r["ts"] == expected]
            if not recovered:
                halt("partial_start")
                return
            warm(recovered[0])
            expected += 60
        if minute > expected + 60:
            halt("gap")
            return
        if expected < start:
            continue
        closed = builder.on_tick(symbol, tick["ltp"], stamp, receipt_ts=receipt)
        if minute > expected and not closed:
            halt("missing_history")
            return
        for bar in closed:
            if bar.ts != expected or now - bar.ts - 60 > 5 or overflow.is_set():
                halt("stale_input")
                return
            expected += 60
            accepted[bar.ts] = asdict(bar)
            recorder.append(
                dict(
                    asdict(bar),
                    type="bar",
                    warmup=False,
                    available_ts=now,
                    volume_basis="unavailable",
                )
            )
            yield bar
