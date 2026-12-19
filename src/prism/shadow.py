"""Read-only mapping of simulated decisions to hypothetical RMS actions."""

from hashlib import sha256
import json


def map_action(decision, configured, kind):
    if kind not in ("batch", "signal") or decision["contract"] != configured:
        return "HOLD"
    actions = {"signal": ("long_entry", "long_exit"), "batch": ("start", "stop")}
    return actions[kind][decision["action"] == "exit"]


def shadow_trace(decisions):
    trace = []
    seen = set()
    for decision in decisions:
        digest = sha256(json.dumps(decision, sort_keys=True).encode()).hexdigest()
        if digest in seen:
            raise ValueError("duplicate mock decision")
        seen.add(digest)
        trace.append(
            dict(
                decision,
                decision_id=digest,
                mode="SHADOW",
                hypothetical={
                    k: map_action(decision, decision["contract"], k)
                    for k in ("batch", "signal")
                },
            )
        )
    return trace
