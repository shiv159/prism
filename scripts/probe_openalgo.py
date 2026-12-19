"""Model candidate decisions only. No OpenAlgo server connection."""
import argparse
import json
import platform
from importlib.metadata import version
from decimal import Decimal, ROUND_HALF_DOWN, ROUND_HALF_UP


def strike(close, step, side, offset):
    sign = {"CE": 1, "PE": -1}[side]
    rounding = ROUND_HALF_UP if sign == 1 else ROUND_HALF_DOWN
    atm = (Decimal(str(close)) / step).to_integral_value(rounding=rounding)
    return (int(atm) + sign * offset) * step


def candidate(kind, mode, expected, configured, exit_signal=False):
    if mode != "sandbox" or not expected or expected != configured:
        return "HOLD"
    actions = {"signal": ("long_entry", "long_exit"), "batch": ("start", "stop")}
    return actions[kind][int(exit_signal)]


def recovery(matches, owned, working, quantity):
    available = set(matches) - set(owned)
    if len(available) != 1 or working or quantity != 0:
        return "FREEZE"
    return "FLAT"


def replay():
    contract = ("NIFTY", "2026-03-24", "CE", strike(22000, 50, "CE", 1), 65)
    changed = (*contract[:3], strike(22060, 50, "CE", 1), 65)
    return {kind: [candidate(kind, "sandbox", contract, actual)
                   for actual in (contract, changed)] for kind in ("signal", "batch")}


def evidence():
    """Keep missing observations distinct from modeled behavior."""
    return {
        "sdk": version("openalgo"),
        "python": platform.python_version(),
        "environment": f"{platform.system()} {platform.machine()} mock",
        "rms_model": replay(),
        "server": {
            "revision": None, "configuration_fingerprint": None,
            "isolated": None, "verified_actions": None, "status_queries": None,
            "evidence": "UNOBSERVED",
        },
        "routes": {
            kind: {case: "UNVERIFIED" for case in ("A1", "A2", "A3", "A4", "A5")}
            for kind in ("signal", "batch")
        },
        "selected_route": None,
        "gate": "HOLD",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", required=True, action="store_true")
    parser.parse_args()
    print(json.dumps(evidence(), sort_keys=True))
