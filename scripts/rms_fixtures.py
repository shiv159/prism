"""Offline oracle for evaluating captured RMS behavior. Never submits actions."""
from dataclasses import dataclass
from datetime import date, datetime
from probe_openalgo import strike


@dataclass(frozen=True)
class Decision:
    strategy: str
    at: datetime
    underlying: str
    expiry: date
    side: str
    offset: int
    step: int
    spot: float
    qty: int
    stop: float

    @property
    def contract(self):
        return (self.underlying, self.expiry, self.side,
                strike(self.spot, self.step, self.side, self.offset), self.qty)


def qualify(d, mode, isolated, kind, leg, today, shadow=False):
    if shadow:
        return "SHADOW"
    if mode != "sandbox" or isolated is not True or kind not in ("batch","signal"):
        return "HOLD"
    if d.at.date() != today or d.expiry < today or d.qty <= 0:
        return "HOLD"
    if leg != d.contract:
        return "HOLD"
    return "long_entry" if kind == "signal" else "start"


def outcome(d, spot, *, stop_state, remaining, working, matched, halted=False):
    if matched != 1 or remaining < 0 or remaining > d.qty:
        return "FREEZE"
    if stop_state not in ("PROTECTED", "CANCELLED", "FILLED"):
        return "FREEZE"
    if remaining == 0:
        return "FLAT" if not working and stop_state != "PROTECTED" else "FREEZE"
    if halted or (spot <= d.stop if d.side == "CE" else spot >= d.stop):
        return "WAIT_FOR_RMS" if working else "VERIFY_RMS_EXIT"
    return "PROTECTED" if working and stop_state == "PROTECTED" else "FREEZE"



def reconcile_snapshot(decision, owners, book):
    """Offline proof required after restart. A missing correlation is unresolved."""
    freeze = ("FREEZE", None)
    if not decision or book.get("current") is not True or book.get("mode") != "sandbox":
        return freeze
    if book.get("working") != [] or book.get("pending") != [] or book.get("signed_units") != 0:
        return freeze
    orders = book.get("orders") or []
    matches = [o for o in orders if o.get("decision") == decision]
    if len(matches) != 1 or matches[0].get("status") != "FILLED":
        return freeze
    identity = matches[0].get("id")
    if not identity or owners.get(identity, decision) != decision:
        return freeze
    if sum(o.get("id") == identity for o in orders) != 1:
        return freeze
    return "FLAT", identity


def session_trace(samples, loss_cap_paise, cutoff):
    """Expected A5 outcomes for a single IST session, including after restart.

    Inputs are chronological account snapshots. Replaying the prefix restores the
    session halt. This function cannot send instructions or confirm broker fills.
    """
    from datetime import time
    from zoneinfo import ZoneInfo

    if type(loss_cap_paise) is not int or loss_cap_paise <= 0:
        raise ValueError("positive integer loss cap required")
    if not time(9, 15) < cutoff <= time(15, 14):
        raise ValueError("invalid fixture cutoff")
    previous = None
    halt = None
    for sample in samples:
        at = sample["at"]
        if at.utcoffset() is None:
            raise ValueError("timezone required")
        now = at.astimezone(ZoneInfo("Asia/Kolkata"))
        if previous and (now <= previous or previous.date() != now.date()):
            raise ValueError("expected ordered samples from one session")
        previous = now
        clock = now.time()
        pnl = (sample.get("realized_net"), sample.get("unrealized"))
        reliable = (sample.get("current") is True
                    and sample.get("mode") == "sandbox"
                    and type(sample.get("kill")) is bool
                    and all(type(x) is int for x in pnl)
                    and isinstance(sample.get("positions"), dict)
                    and all(type(q) is int for q in sample["positions"].values())
                    and isinstance(sample.get("working"), list)
                    and isinstance(sample.get("pending"), list))
        if not reliable or sample["pending"]:
            halt = "UNKNOWN"
        elif halt is None:
            if sample["kill"]:
                halt = "KILL"
            elif sum(pnl) <= -loss_cap_paise:
                halt = "LOSS"
            elif clock >= cutoff:
                halt = "SCHEDULE"
        flat = reliable and not (any(sample["positions"].values())
                                 or sample["working"] or sample["pending"])
        if halt is None:
            state = "PREOPEN" if clock < time(9, 15) else "MONITOR"
        elif not flat and clock >= time(15, 45, 30):
            state = "CRITICAL"
        elif halt == "UNKNOWN" or sample["pending"]:
            state = "FREEZE"
        elif flat:
            state = "HALTED_FLAT"
        elif clock >= time(15, 30):
            state = "POST_1530_FLATTEN_GUARD"
        else:
            state = "VERIFY_RMS_EXIT"
        yield halt, state
