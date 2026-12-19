"""Offline fixtures with an injected mock transport."""
from datetime import date, timedelta
from math import isfinite


def manifest():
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
        cases.append(dict(route="rollingoption", day=day, underlying=symbol,
                          expiry=expiry, code=code, offset=offset, side=side))
    for case in cases:
        case["end"] = str(date.fromisoformat(case["day"]) + timedelta(days=1))
    return cases


def validate(row, rolling):
    fields = ["timestamp", "open", "high", "low", "close", "volume"]
    if rolling:
        fields += ["strike", "spot", "iv", "oi"]
    times = row["timestamp"]
    if not times or times != sorted(set(times)):
        raise ValueError("invalid timestamps")
    for key in fields:
        if len(row[key]) != len(times) or not all(map(isfinite, row[key])):
            raise ValueError("invalid column")


def simulate(cases, reply):
    if len(cases) > 10:
        raise ValueError("budget exceeded")
    confirmed = 0
    for case in cases:
        try:
            status, row = reply(case)
            if status != 200:
                break
            validate(row, case["route"] == "rollingoption")
        except (ValueError, KeyError, TypeError, TimeoutError):
            break
        confirmed += 1
    return confirmed


def fixture(case):
    return 200, dict(timestamp=[1710000000], open=[100], high=[101], low=[99],
                     close=[100], volume=[5], strike=[22000], spot=[22010],
                     iv=[15], oi=[10])


def request(case):
    base = "https://api.dhan.co/v2/charts/"
    payload = dict(securityId={"NIFTY": "13", "BANKNIFTY": "25"}[case["underlying"]],
                   interval="1", fromDate=case["day"], toDate=case["end"])
    if case["route"] == "intraday":
        payload.update(exchangeSegment="IDX_I", instrument="INDEX", oi=False)
        return base + "intraday", payload
    if case["route"] != "rollingoption":
        raise ValueError("route refused")
    offset = case["offset"]
    payload.update(exchangeSegment="NSE_FNO", instrument="OPTIDX",
                   expiryFlag=case["expiry"], expiryCode=str(case["code"]),
                   strike="ATM" + (f"{offset:+d}" if offset else ""),
                   drvOptionType={"CE":"CALL", "PE":"PUT"}[case["side"]],
                   requiredData="open high low close volume strike spot iv oi".split())
    return base + "rollingoption", payload


def mock_batch(directory, handler, pause):
    import json
    import os
    import httpx

    path = directory / "mock-batch.jsonl"
    # A single exclusive reservation survives interruptions and prevents resends.
    with path.open("x", encoding="utf8") as ledger, httpx.Client(
            transport=httpx.MockTransport(handler), trust_env=False,
            follow_redirects=False, timeout=15) as client:
        def record(**fields):
            print(json.dumps(fields, sort_keys=True), file=ledger, flush=True)
            os.fsync(ledger.fileno())

        for i, case in enumerate(manifest()[:10], 1):
            if i > 1:
                pause(0.26)
            url, body = request(case)
            record(attempt=i, params=body)
            try:
                reply = client.post(url, json=body, headers={"access-token": "mock-canary"})
                if reply.status_code != 200:
                    record(stop="HTTP", status=reply.status_code)
                    break
                row = reply.json()
                if "side" in case:
                    row = row["data"][case["side"].lower()]
                validate(row, "side" in case)
                times = row["timestamp"]
                record(observed=i, rows=len(times), first=times[0], last=times[-1])
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                record(stop="transport or schema mismatch")
                break
    return path
