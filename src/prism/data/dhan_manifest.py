"""Dhan v2 read-only Gate-1 probe manifest, request builder, and column validator."""

from __future__ import annotations

from datetime import date, timedelta
from math import isfinite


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


def validate(row: dict, rolling: bool) -> None:
    fields = ["timestamp", "open", "high", "low", "close", "volume"]
    if rolling:
        fields += ["strike", "spot", "iv", "oi"]
    times = row["timestamp"]
    if not times or times != sorted(set(times)):
        raise ValueError("invalid timestamps")
    for key in fields:
        if len(row[key]) != len(times) or not all(map(isfinite, row[key])):
            raise ValueError("invalid column")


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
