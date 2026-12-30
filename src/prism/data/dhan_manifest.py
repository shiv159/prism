"""Dhan v2 read-only Gate-1 probe manifest, request builder, and column validator."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from math import isfinite

_IST = timezone(timedelta(hours=5, minutes=30))


def manifest() -> list[dict]:
    cases = []
    for day in ("2026-03-09", "2026-03-10"):
        cases.append(dict(route="intraday", day=day, underlying="NIFTY"))
    for day, symbol, expiry, code, offset, side in [
        ("2022-06-08", "NIFTY", "WEEK", 1, 0, "CE"),
        ("2022-06-08", "NIFTY", "WEEK", 1, 0, "PE"),
        ("2024-11-12", "BANKNIFTY", "WEEK", 1, 0, "CE"),
        ("2024-11-14", "BANKNIFTY", "MONTH", 1, 0, "CE"),
        ("2024-11-06", "BANKNIFTY", "WEEK", 1, 0, "CE"),
        ("2024-11-06", "BANKNIFTY", "WEEK", 2, 0, "CE"),
        ("2026-03-23", "NIFTY", "WEEK", 1, 10, "CE"),
        ("2026-03-10", "BANKNIFTY", "MONTH", 1, -3, "PE"),
    ]:
        cases.append(
            dict(
                route="rollingoption",
                day=day,
                underlying=symbol,
                expiry=expiry,
                code=code,
                offset=offset,
                side=side,
            )
        )
    for case in cases:
        case["end"] = str(date.fromisoformat(case["day"]) + timedelta(days=1))
    return cases


def _is_real_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def validate(
    row: dict,
    rolling: bool,
    *,
    expected_start: str | None = None,
    expected_end: str | None = None,
) -> None:
    fields = ["timestamp", "open", "high", "low", "close", "volume"]
    if rolling:
        fields += ["strike", "spot", "iv", "oi"]
    times = row["timestamp"]
    if not isinstance(times, list) or not times:
        raise ValueError("invalid timestamps")
    if not all(_is_real_number(t) and t == int(t) and int(t) % 60 == 0 for t in times):
        raise ValueError("invalid timestamps")
    ts_ints = [int(t) for t in times]
    if ts_ints != sorted(set(ts_ints)):
        raise ValueError("invalid timestamps")
    for key in fields:
        col = row[key]
        if not isinstance(col, list) or len(col) != len(ts_ints) or not all(map(_is_real_number, col)):
            raise ValueError(f"invalid column: {key}")

    if not rolling and "open_interest" in row and row["open_interest"] is not None:
        ois = row["open_interest"]
        if (
            not isinstance(ois, list)
            or len(ois) != len(ts_ints)
            or not all(_is_real_number(v) and v >= 0 for v in ois)
        ):
            raise ValueError("invalid column: open_interest")

    if expected_start is not None or expected_end is not None:
        start_iso = date.fromisoformat(expected_start).isoformat() if expected_start else None
        end_iso = date.fromisoformat(expected_end).isoformat() if expected_end else None
        for ts in ts_ints:
            day_iso = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_IST).date().isoformat()
            if (start_iso is not None and day_iso < start_iso) or (
                end_iso is not None and day_iso >= end_iso
            ):
                raise ValueError(
                    f"out-of-window timestamp {ts} ({day_iso}) not in [{start_iso}, {end_iso})"
                )

    opens, highs, lows, closes, vols = (
        row["open"], row["high"], row["low"], row["close"], row["volume"]
    )
    for i in range(len(ts_ints)):
        o, h, l, c, v = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]), float(vols[i])
        if l <= 0.0 or h < l or l > min(o, c) or h < max(o, c):
            raise ValueError(f"invalid OHLC bar at ts={ts_ints[i]}")
        if v < 0.0:
            raise ValueError(f"negative volume at ts={ts_ints[i]}")
        if rolling:
            if float(row["strike"][i]) <= 0.0 or float(row["spot"][i]) <= 0.0:
                raise ValueError(f"non-positive strike or spot at ts={ts_ints[i]}")
            if float(row["iv"][i]) < 0.0 or float(row["oi"][i]) < 0.0:
                raise ValueError(f"negative iv or oi at ts={ts_ints[i]}")


def request(case: dict) -> tuple[str, dict]:
    base = "https://api.dhan.co/v2/charts/"
    payload = dict(
        securityId={"NIFTY": "13", "BANKNIFTY": "25"}[case["underlying"]],
        interval="1",
        fromDate=case["day"],
        toDate=case["end"],
    )
    if case["route"] == "intraday":
        payload.update(exchangeSegment="IDX_I", instrument="INDEX", oi="false")
        return base + "intraday", payload
    if case["route"] != "rollingoption":
        raise ValueError("route refused")
    offset = case["offset"]
    payload.update(
        exchangeSegment="NSE_FNO",
        instrument="OPTIDX",
        expiryFlag=case["expiry"],
        expiryCode=str(case["code"]),
        strike="ATM" + (f"{offset:+d}" if offset else ""),
        drvOptionType={"CE": "CALL", "PE": "PUT"}[case["side"]],
        requiredData="open high low close volume strike spot iv oi".split(),
    )
    return base + "rollingoption", payload
