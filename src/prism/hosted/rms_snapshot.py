"""Read saved Strategy API responses. Never infer complete evidence or issue requests."""

from datetime import datetime
from prism.core.decisions import IST
from prism.hosted.rms import BASELINE, _check, _id

SOURCE = "openalgo-strategy-capture-v1"
GAPS = (
    "non_atomic_reads",
    "history_completeness_unverified",
    "account_and_exclusive_ownership_unverified",
    "decision_and_expected_contract_unlinked",
    "dated_contract_terms_unverified",
    "analyzer_fills_positions_and_fees_missing",
    "event_resolution_unverified",
    "independent_exits_unverified",
)


def _instant(raw):
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    _check(value.utcoffset() is not None)
    return value


def _status(data, side, issues):
    (leg,) = data["legs"]
    scheduler = data["scheduler"]
    if (
        data["live_enabled"] is not False
        or data["strategy_kind"] != "batch"
        or data["strategy_type"] != "intraday"
        or data["underlying"] != BASELINE["underlying"]
        or data["product"] != BASELINE["product"]
        or data["exit_time"] != BASELINE["exit_at"]
        or data["overall_sl_mtm"] != BASELINE["overall_sl_mtm"]
        or data["overall_target_mtm"]
        or data["lock_profit"]
        or data["trail_sl_to_entry"] is not False
        or scheduler
        and scheduler.get("enabled") is not False
        or leg["segment"] != "options"
        or leg["position"] != "B"
        or leg["option_type"] != side
        or leg["strike_mode"] != "atm"
        or leg["atm_offset"] != "ATM"
        or _id(leg["lots"]) != 1
        or leg.get("risk_unit") != "percent"
        or leg.get("sl_pts") != BASELINE["sl_pct"]
        or leg.get("target_pts") != BASELINE["target_pct"]
        or leg.get("trail")
    ):
        issues.add("configuration_mismatch")
    if data["webhook_locked"] is not True:
        issues.add("webhook_unlocked")
    return dict(
        side=side,
        active_run_id=data["current_run_id"],
        strategy_status=data["status"],
        expiry_policy=leg["expiry"],
    )


def _map_pair(captures, rms_ids, run_limit, event_limit):
    _check(set(captures) == set(rms_ids) == {"CE", "PE"})
    _check(_id(rms_ids["CE"]) != _id(rms_ids["PE"]))
    _check(_id(run_limit) <= 500 and _id(event_limit) <= 1000)
    issues = set(GAPS)
    out = dict(
        source=SOURCE,
        complete=False,
        eligible=False,
        status={},
        runs=[],
        orders=[],
        events=[],
        fills=[],
        positions=[],
    )
    seen = {name: set() for name in ("runs", "orders", "events")}
    for side, sid in rms_ids.items():
        raw = captures[side]
        for name in ("status", "runs", "orders", "events"):
            _check(raw[name]["status"] == "success")
            if name != "status":
                _check(isinstance(raw[name]["data"], list))
                for row in raw[name]["data"]:
                    ident = _id(row["id"])
                    _check(ident not in seen[name])
                    seen[name].add(ident)
        for name, limit in (("runs", run_limit), ("events", event_limit)):
            count = len(raw[name]["data"])
            _check(count <= limit)
            if count == limit:
                issues.add(name + "_possibly_truncated")

        data = raw["status"]["data"]
        _check(_id(data["id"]) == sid)
        out["status"][sid] = _status(data, side, issues)
        current = data["current_run_id"]
        active = raw["status"]["run"]
        runs = {r["id"]: r for r in raw["runs"]["data"]}
        if current is not None:
            _id(current)
            issues.add("current_run")
            if current not in runs or runs[current] != active:
                issues.add("inconsistent_current_run")
        elif active is not None or data["status"] != "stopped":
            issues.add("inconsistent_current_run")
        for rid, r in runs.items():
            _check(_id(r["strategy_id"]) == sid)
            start = _instant(r["started_at"])
            stop = _instant(r["stopped_at"]) if r["stopped_at"] is not None else None
            if r["mode"] != "sandbox":
                issues.add("non_sandbox_run")
            if r["trigger_source"] != "manual":
                issues.add("external_trigger")
            if (stop is None) != (rid == current) or stop and stop < start:
                issues.add("inconsistent_current_run")
            out["runs"].append(
                dict(
                    rms_strategy_id=sid,
                    rms_run_id=rid,
                    mode=r["mode"],
                    session_date=start.astimezone(IST).date().isoformat(),
                    start_ts=start.timestamp(),
                    stop_ts=stop.timestamp() if stop else None,
                    exit_reason=r["stop_reason"],
                    pnl_realized=r["pnl_realized"],
                    trigger_source=r["trigger_source"],
                )
            )
        for name in ("orders", "events"):
            for r in raw[name]["data"]:
                rid = r["run_id"]
                if rid is not None:
                    _id(rid)
                if rid not in runs:
                    issues.add("unlinked_" + name)
                ref = dict(rms_strategy_id=sid, rms_run_id=rid)
                if name == "events":
                    _check(_id(r["strategy_id"]) == sid)
                    out[name].append(
                        dict(
                            ref,
                            event_id=r["id"],
                            ts=_instant(r["ts"]).timestamp(),
                            kind=r["kind"],
                            severity=r["severity"],
                        )
                    )
                    continue
                qty, filled = _id(r["qty"]), r["filled_qty"]
                if filled is None:
                    issues.add("missing_fill_quantity")
                else:
                    _check(type(filled) is int and 0 <= filled <= qty)
                status = {
                    "complete": "filled",
                    "pending": "pending",
                    "open": "pending",
                    "cancelled": "cancelled",
                    "rejected": "rejected",
                }[r["status"]]
                if status == "pending":
                    issues.add("outstanding_order")
                    if filled:
                        status = "partial"
                if (status == "filled" and filled != qty) or (
                    status == "rejected" and filled
                ):
                    issues.add("inconsistent_fill_quantity")
                if (
                    r["exchange"] != BASELINE["exchange"]
                    or r["product"] != BASELINE["product"]
                ):
                    issues.add("order_terms_mismatch")
                out[name].append(
                    dict(
                        ref,
                        order_id=str(r["id"]),
                        broker_order_id=r["broker_order_id"],
                        symbol=r["symbol"],
                        exchange=r["exchange"],
                        product=r["product"],
                        action=r["action"],
                        quantity=qty,
                        filled_quantity=filled,
                        status=status,
                        avg_fill_price=r["avg_fill_price"],
                    )
                )
    out["gaps"] = sorted(issues)
    return out


def map_rms_capture(captures, rms_ids, *, run_limit=100, event_limit=500):
    """Map both sides' unfiltered saved responses, using the actual requested limits."""
    try:
        return _map_pair(captures, rms_ids, run_limit, event_limit)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("Invalid Strategy API capture") from None
