"""Offline protocol for an injected, normalized sandbox RMS adapter."""

import hashlib
import json
import math
from decimal import Decimal
from datetime import date, datetime, time

from prism.core.decisions import IST


BASELINE = dict(
    underlying="NIFTY",
    exchange="NFO",
    product="MIS",
    action="BUY",
    expiry_policy="nearest_verified",
    offset=0,
    sl_pct=20,
    target_pct=40,
    overall_sl_mtm=2400,
    entry_until="15:00",
    exit_at="15:05",
    cutoff="15:10",
    reentry=False,
    trailing=False,
    spot_exit=False,
    scheduler=False,
    external_trigger=False,
    live_enabled=False,
    independent_exits=True,
)


def _check(ok):
    if not ok:
        raise ValueError("Invalid RMS evidence")


def _number(n):
    _check(type(n) in (int, float) and math.isfinite(n))
    return n


def _id(n):
    _check(type(n) is int and n > 0)
    return n


def config_digest(config):
    return hashlib.sha256(
        json.dumps(
            config, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def _binding(b, day):
    ids, cfg = b["rms_ids"], b["config"]
    _check(isinstance(b["account_alias"], str) and b["account_alias"].strip())
    _check(set(ids) == {"CE", "PE"} and _id(ids["CE"]) != _id(ids["PE"]))
    _check(config_digest(cfg) == b["rms_config_digest"])
    for key, value in BASELINE.items():
        _check(type(cfg[key]) is type(value) and cfg[key] == value)
    _check(
        _id(cfg["quantity"]) == _id(cfg["lot_size"]) and _number(cfg["tick_size"]) > 0
    )
    _check(date.fromisoformat(cfg["expiry"]) >= date.fromisoformat(day))
    _check(_number(cfg["slippage_reserve"]) >= 0)


def _contract(c, cfg, side):
    for field in (
        "underlying",
        "exchange",
        "product",
        "expiry",
        "quantity",
        "lot_size",
        "tick_size",
    ):
        _check(c[field] == cfg[field] and type(c[field]) is type(cfg[field]))
    _check(c["opt_type"] == side and _number(c["strike"]) > 0)


def _key(row):
    return _id(row["rms_strategy_id"]), _id(row["rms_run_id"])


def _read(client, b, day):
    _binding(b, day)
    snap = client.snapshot(b["account_alias"], b["rms_ids"], day)
    _check(
        snap["complete"] is True and snap["owner"] == "hosted" and not snap.get("gaps")
    )
    _check(snap["mode"] == "sandbox" and snap["account_alias"] == b["account_alias"])
    _check(snap["session_date"] == day)
    sides = {v: k for k, v in b["rms_ids"].items()}
    _check(set(snap["status"]) == set(sides))
    flat = True
    for sid, side in sides.items():
        st = snap["status"][sid]
        _check(st["side"] == side and st["mode"] == "sandbox")
        _check(config_digest(st["config"]) == b["rms_config_digest"])
        flat &= st["active_run_id"] is None
    for name in ("runs", "orders", "fills", "positions", "events"):
        _check(isinstance(snap[name], list))
    runs, decisions, orders, balances, alerts = {}, {}, {}, {}, []
    count = 0
    loss = Decimal(0)
    for r in snap["runs"]:
        key = _key(r)
        decision = r["decision_id"]
        _check(
            isinstance(decision, str) and decision.strip() and decision not in decisions
        )
        _check(key not in runs and r["mode"] == "sandbox" and r["owner"] == "hosted")
        _check(
            date.fromisoformat(r["session_date"]).isoformat()
            == r["session_date"]
            <= day
        )
        _check(r["status"] in ("closed", "rejected", "pending", "active"))
        runs[key] = decisions[decision] = r
        balances[key] = 0
        flat &= r["status"] in ("closed", "rejected")
        if r["session_date"] == day:
            count += 1
            _contract(r["expected_contract"], b["config"], sides[key[0]])
            if r["status"] in ("closed", "rejected"):
                _check(_number(r["costs"]) >= 0)
                loss += max(0, -Decimal(str(_number(r["gross_pnl"])))) + Decimal(
                    str(r["costs"])
                )
        if r["contract"] != r["expected_contract"]:
            alerts.append("contract_mismatch")
    for name in ("orders", "fills", "positions", "events"):
        for row in snap[name]:
            _check(row.get("mode", "sandbox") == "sandbox")
            _check(row.get("owner", "hosted") == "hosted")
            key = _key(row)
            r = runs[key]
            if name == "events":
                _check(row["resolved"] is True and row.get("owned", True) is True)
                continue
            _check(row["contract"] == r["contract"])
            if name == "positions":
                _check(type(row["quantity"]) is int)
                flat &= row["quantity"] == 0
                continue
            order = (key, row["order_id"])
            qty = _id(row["quantity"])
            if name == "orders":
                filled = row["filled_quantity"]
                _check(
                    type(filled) is int and 0 <= filled <= qty and order not in orders
                )
                _check(
                    row["status"]
                    in ("filled", "cancelled", "rejected", "pending", "partial")
                )
                _check(row["status"] != "filled" or filled == qty)
                _check(row["status"] != "rejected" or filled == 0)
                flat &= row["status"] in ("filled", "cancelled", "rejected")
                orders[order] = filled
            else:
                orders[order] -= qty
                _check(row["action"] in ("BUY", "SELL"))
                balances[key] += qty if row["action"] == "BUY" else -qty
    flat &= not any(orders.values()) and not any(balances.values())
    remaining = 5000 - loss
    eligible = (
        flat
        and not alerts
        and count < 2
        and remaining >= 2500 + Decimal(str(b["config"]["slippage_reserve"]))
    )
    return dict(
        flat=flat,
        eligible=eligible,
        alerts=alerts,
        starts=count,
        remaining=float(remaining),
        runs=decisions,
        as_of=_number(snap["as_of"]),
    )


def _inspect(client, binding, day, guard, db):
    result = _read(client, binding, day)
    if guard:
        now = guard.clock()
        if not 0 <= now - result["as_of"] <= 5:
            result["alerts"].append("stale_snapshot")
        if not guard.reconcile(db, binding, result["runs"]):
            result["alerts"].append("unresolved_intent")
        local = datetime.fromtimestamp(now, IST)
        if not result["flat"] and (
            day < local.date().isoformat() or local.time() >= time(15, 10)
        ):
            result["alerts"].append("closure_unconfirmed")
        if result["alerts"]:
            result["eligible"] = False
    return result


def reconcile_pair(client, binding, session_date, guard=None):
    try:
        if guard:
            with guard.locked() as db:
                return _inspect(client, binding, session_date, guard, db)
        return _read(client, binding, session_date)
    except Exception:
        return dict(flat=False, eligible=False, alerts=["unknown_evidence"])


def _authorized(d, b, guard, day):
    now = guard.clock()
    local = datetime.fromtimestamp(now, IST)
    return (
        local.date().isoformat() == day
        and time(9, 15) <= local.time() < time(15)
        and 0 <= now - _number(d["ts"]) < 60
        and 0 <= now - _number(d["feed_ts"]) <= 5
        and b.get("require_exact_pre_entry", False) is False
        and b.get("resolution_policy", "exact_match")
        in ("exact_match", "dynamic_atm_experiment")
        and guard.authority(d, b) is True
    )


def request_start(decision, binding, client, guard):
    blocked = dict(status="blocked", reason="entry_not_authorized")
    unknown = dict(status="unknown", reason="reconciliation_required")
    try:
        day = datetime.fromtimestamp(guard.clock(), IST).date().isoformat()
        contract = decision["contract"]
        side = contract["opt_type"]
        sid = binding["rms_ids"][side]
        did = decision["decision_id"]
        _check(isinstance(did, str) and did.strip())
        _contract(contract, binding["config"], side)
        with guard.locked() as db:
            state = _inspect(client, binding, day, guard, db)
            if (
                not state["eligible"]
                or did in state["runs"]
                or not _authorized(decision, binding, guard, day)
            ):
                return blocked
            guard.reserve(db, binding, day, decision, sid)
    except (KeyError, ValueError, TypeError):
        return blocked
    except Exception:
        return unknown
    try:
        if (
            not _authorized(decision, binding, guard, day)
            or not 0 <= guard.clock() - state["as_of"] <= 5
        ):
            return blocked
        ack = client.batch_start(strategy_id=sid, mode="sandbox", decision_id=did)
        _check(
            ack["mode"] == "sandbox"
            and ack["decision_id"] == did
            and _key(ack)[0] == sid
        )
        run = ack["rms_run_id"]
        with guard.locked() as db:
            guard.bind(db, binding, did, run)
        state = reconcile_pair(client, binding, day, guard)
        r = state["runs"][did]
        _check(_key(r) == (sid, run) and r["expected_contract"] == contract)
        return dict(
            status="started",
            decision_id=did,
            rms_strategy_id=sid,
            rms_run_id=run,
            expected_contract=contract,
            actual_contract=r["contract"],
            ts=decision["ts"],
            resolution_policy=binding.get("resolution_policy", "exact_match"),
            exact_match=contract == r["contract"],
            alerts=state["alerts"],
        )
    except Exception:
        return unknown
