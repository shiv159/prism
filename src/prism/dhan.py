"""Dhan SDK historical requests with a synthetic transport only."""

from datetime import date, timedelta
import numpy as np
import pandas as pd
from dhanhq import dhanhq
from .data import IST
from .history import built_in, LEGS, schedule, validate_frame


class MockHistory:
    intraday_minute_data = dhanhq.intraday_minute_data
    expired_options_data = dhanhq.expired_options_data

    def __init__(self, first, last):
        self.dhan_http = self
        days = built_in().timestamp.str[:10]
        self.frame = built_in().loc[days.between(first, last)]
        self.stamps = [
            int(t.timestamp())
            for t in pd.to_datetime(self.frame.timestamp).dt.tz_localize(IST)
        ]

    def post(self, endpoint, body):
        f = self.frame
        if endpoint == "/charts/intraday":
            values = {
                key: f[key if body["securityId"] == "13" else "vix"].tolist()
                for key in ("open", "high", "low", "close")
            }
            return dict(status="success", data=dict(timestamp=self.stamps, **values))
        if endpoint != "/charts/rollingoption":
            raise ValueError
        side = "ce" if body["drvOptionType"] == "CALL" else "pe"
        offset = int(body["strike"][3:] or 0)
        strikes = ((f.open.to_numpy() + 25) // 50 + offset) * 50
        premium = 100 + (f.open.to_numpy() - strikes) * (0.5 if side == "ce" else -0.5)
        return dict(
            status="success",
            data={
                side: dict(
                    timestamp=self.stamps,
                    strike=strikes.tolist(),
                    open=premium.tolist(),
                )
            },
        )


def series(reply, keys, expected=None):
    if reply.get("status") != "success":
        raise ValueError("Mock historical request failed")
    frame = pd.DataFrame({k: reply["data"][k] for k in ["timestamp", *keys]})
    if (
        frame.empty
        or not frame.timestamp.is_monotonic_increasing
        or frame.timestamp.duplicated().any()
        or not np.isfinite(frame.values).all()
        or (frame <= 0).any().any()
    ):
        raise ValueError("Invalid historical series")
    if expected is not None and not frame.timestamp.equals(expected):
        raise ValueError("Unaligned historical minutes")
    return frame


def download(first, last):
    if (
        not isinstance(first, str)
        or not isinstance(last, str)
        or first not in schedule()
        or last not in schedule()
        or first > last
    ):
        raise ValueError("Invalid mock date range")
    client = MockHistory(first, last)
    period = dict(
        from_date=first,
        to_date=str(date.fromisoformat(last) + timedelta(days=1)),
        interval=1,
    )

    def index(symbol, keys):
        return series(
            client.intraday_minute_data(symbol, "IDX_I", "INDEX", **period), keys
        )

    spot = index("13", ["open", "high", "low", "close"])
    vix = index("MOCK_VIX", ["close"])
    if not vix.timestamp.equals(spot.timestamp):
        raise ValueError("Unaligned VIX")
    spot["vix"] = vix.close
    for side in ("ce", "pe"):
        streams = []
        for offset in range(-3, 4):
            label = "ATM" + (f"{offset:+d}" if offset else "")
            reply = client.expired_options_data(
                "13",
                "NSE_FNO",
                "OPTIDX",
                "WEEK",
                1,
                label,
                "CALL" if side == "ce" else "PUT",
                ["strike", "open"],
                **period,
            )
            if reply.get("status") != "success" or not reply.get("data", {}).get(side):
                raise ValueError("Missing rolling option")
            streams.append(
                series(
                    dict(status="success", data=reply["data"][side]),
                    ["strike", "open"],
                    spot.timestamp,
                )
            )
        chain = pd.concat(streams).pivot(
            index="timestamp", columns="strike", values="open"
        )
        for k, s in LEGS:
            if s == side.upper():
                spot[f"{k}{s}"] = spot.timestamp.map(chain[k]) if k in chain else np.nan
    spot.timestamp = (
        pd.to_datetime(spot.timestamp, unit="s", utc=True)
        .dt.tz_convert(IST)
        .dt.strftime("%Y-%m-%d %H:%M")
    )
    if spot.timestamp.iloc[0][:10] != first or spot.timestamp.iloc[-1][:10] != last:
        raise ValueError("Incomplete range")
    return validate_frame(
        spot[
            [
                "timestamp",
                "open",
                "high",
                "low",
                "close",
                "vix",
                *[f"{k}{s}" for k, s in LEGS],
            ]
        ]
    )
