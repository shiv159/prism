"""Local mock profiles. One writer under Workspace.lock, atomic snapshots."""

import json
import re
from datetime import time
from uuid import uuid4

from openalgo import ta

COMMON = dict(rsi_min=0, rsi_max=100, atr_min=0, trend=0, start="09:30")
OPTIONS = dict(**COMMON, end="14:00", vix_min=10, vix_max=30)
FUTURES = dict(**COMMON, end="14:45")


def filters(values, futures):
    defaults = FUTURES if futures else OPTIONS
    if not isinstance(values, dict) or values.keys() != defaults.keys():
        raise ValueError("invalid filters")
    for field in ("start", "end"):
        if not isinstance(values[field], str) or not re.fullmatch(
            r"\d\d:\d\d", values[field]
        ):
            raise ValueError("invalid time")
        time.fromisoformat(values[field])
    if not "09:30" <= values["start"] < values["end"] <= "15:00":
        raise ValueError("invalid entry window")
    for k, v in values.items():
        if k not in ("start", "end") and (
            type(v) not in (int, float) or not 0 <= v <= 100
        ):
            raise ValueError("invalid threshold")
    if type(values["trend"]) is not int or values["trend"] == 1:
        raise ValueError("invalid EMA")
    for key in ["rsi"] if futures else ["rsi", "vix"]:
        if values[key + "_min"] >= values[key + "_max"]:
            raise ValueError("thresholds reversed")
    return values


def spot_allows(bars, direction, f):
    """Pass only the closed Spot prefix to SDK indicators."""
    close = [b.close for b in bars]
    if f["trend"]:
        ema = ta.ema(close, f["trend"])[-1]
        if not direction * (close[-1] - ema) > 0:
            return False
    if f["rsi_min"] or f["rsi_max"] < 100:
        if not f["rsi_min"] <= ta.rsi(close, 14)[-1] <= f["rsi_max"]:
            return False
    if f["atr_min"]:
        atr = ta.atr([b.high for b in bars], [b.low for b in bars], close, 14)[-1]
        if not atr >= f["atr_min"]:
            return False
    return True


class Library:
    def __init__(self, root):
        self.file = root / "strategies.json"

    def read(self):
        return (
            json.loads(self.file.read_text(encoding="utf8"))
            if self.file.exists()
            else {}
        )

    def resolve(self, key, revision):
        if not isinstance(key, str) or type(revision) is not int:
            raise ValueError
        profile = self.read().get(key)
        if not profile or revision != profile["revision"]:
            raise ValueError("stale strategy")
        return profile

    def save(self, body, validate):
        if not isinstance(body, dict) or set(body) != {
            "id",
            "revision",
            "name",
            "enabled",
            "kind",
            "settings",
            "filters",
        }:
            raise ValueError
        library = self.read()
        if body["id"] is None and body["revision"] == 0:
            key = uuid4().hex
        else:
            key = self.resolve(body["id"], body["revision"])["id"]
        name = body["name"]
        if not isinstance(name, str) or not re.fullmatch(
            r"[\w][\w .()+-]{0,59}", name.strip()
        ):
            raise ValueError("invalid name")
        if any(
            k != key and x["name"].casefold() == name.strip().casefold()
            for k, x in library.items()
        ):
            raise ValueError("duplicate name")
        if type(body["enabled"]) is not bool or body["kind"] not in (
            "options",
            "futures",
        ):
            raise ValueError
        futures = body["kind"] == "futures"
        filters(body["filters"], futures)
        validate(body["settings"], futures)
        profile = dict(body, id=key, revision=body["revision"] + 1, name=name.strip())
        library[key] = profile
        temp = self.file.with_suffix(".tmp")
        temp.write_text(json.dumps(library, indent=2), encoding="utf8")
        temp.replace(self.file)
        return profile
