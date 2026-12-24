"""Offline, read-only reconciliation of a single release's sandbox evidence."""

import json
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from hashlib import sha256
from pathlib import Path

from prism.core.decisions import ts_to_ist_date, ts_to_ist_time, MAX_SQUARE_OFF_CUTOFF
from prism.hosted.evidence import read_events
from prism.hosted.rms_snapshot import SOURCE

IDENTITY = (
    "origin_run_id",
    "strategy_id",
    "config_fingerprint",
    "release_digest",
    "host_script_id",
)
TERMS = (
    "underlying",
    "expiry",
    "strike",
    "opt_type",
    "quantity",
    "lot_size",
    "tick_size",
    "exchange",
    "product",
)


def number(value):
    n = Decimal(str(value))
    if not n.is_finite():
        raise ValueError("invalid amount")
    return n


def paise(value):
    return int((number(value) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def quote(row):
    if row.get("bid") is None or row.get("ask") is None:
        return None
    bid, ask = number(row["bid"]), number(row["ask"])
    if not 0 < bid <= ask:
        raise ValueError("invalid quote")
    return dict(bid=float(bid), ask=float(ask), spread=float(ask - bid))


def key(row):
    return row["rms_strategy_id"], row["rms_run_id"]


def index(rows, field):
    result = {}
    for row in rows:
        value = row[field]
        if not isinstance(value, str) or not value.strip() or value in result:
            raise ValueError("duplicate or missing identifier")
        result[value] = row
    return result


def contract(row):
    return {k: row["contract"][k] for k in TERMS}


def compare_trade(row, decision, ack, model, start, records):
    issues = row["issues"]
    expected = ack["expected_contract"]
    day = model["session_date"]
    signal = decision["signal"]
    row.update(expected={k: expected[k] for k in TERMS}, actual=contract(start))
    if (
        key(ack) != key(start)
        or not all(key(start))
        or day != start["session_date"]
        or day != ts_to_ist_date(decision["ts"])
        or model["decision_ts"] != decision["ts"]
    ):
        issues.append("identity")
    qty = expected["quantity"]
    if (
        not all(expected[k] for k in TERMS)
        or type(qty) is not int
        or qty <= 0
        or type(expected["lot_size"]) is not int
        or expected["lot_size"] <= 0
        or qty % expected["lot_size"]
        or number(expected["tick_size"]) <= 0
        or date.fromisoformat(expected["expiry"]) < date.fromisoformat(day)
        or signal["side"] not in ("CE", "PE")
        or signal["side"] != expected["opt_type"]
        or signal["strike"] != expected["strike"]
        or model["qty"] != qty
        or any(
            model[k] != expected[k]
            for k in ("underlying", "expiry", "strike", "opt_type")
        )
        or start["expected_contract"] != expected
        or row["actual"] != row["expected"]
        or ack.get("actual_contract") not in (None, expected)
        or any(
            contract(r) != row["expected"]
            for group in ("orders", "fills", "positions")
            for r in records[group]
        )
    ):
        issues.append("contract")
    if start["status"] != "closed" or any(
        p["quantity"] != 0 for p in records["positions"]
    ):
        issues.append("unresolved exposure")
    orders = index(records["orders"], "order_id")
    fills = sorted(records["fills"], key=lambda f: f["ts"])
    row.update(
        order_statuses=[o["status"] for o in orders.values()], fill_count=len(fills)
    )
    if not fills:
        issues.append("no fills")
        return
    index(fills, "fill_id")
    for oid, order in orders.items():
        matched = [f for f in fills if f["order_id"] == oid]
        if (
            order["status"] != "filled"
            or not matched
            or not order["quantity"]
            == order["filled_quantity"]
            == sum(f["quantity"] for f in matched)
            or any(f["action"] != order["action"] for f in matched)
        ):
            issues.append("unresolved order " + oid)
    if any(f["order_id"] not in orders for f in fills):
        issues.append("orphan fill")
    amounts = {"BUY": Decimal(0), "SELL": Decimal(0)}
    counts = dict.fromkeys(amounts, 0)
    for f in fills:
        action, units = f["action"], f["quantity"]
        if type(units) is not int or units <= 0 or number(f["price"]) <= 0:
            raise ValueError("invalid fill")
        counts[action] += units
        amounts[action] += number(f["price"]) * units
        if counts["SELL"] > counts["BUY"]:
            issues.append("unowned sale")
    if counts["BUY"] != qty or counts["SELL"] != qty:
        issues.append("quantity")
        return
    start_ts = start["start_ts"]
    exit_ts = fills[-1]["ts"]
    if (
        not decision["as_of_ts"] <= start_ts <= fills[0]["ts"]
        or ts_to_ist_date(exit_ts) != day
        or ts_to_ist_time(exit_ts) > MAX_SQUARE_OFF_CUTOFF
    ):
        issues.append("timing")
    gross = amounts["SELL"] - amounts["BUY"]
    fees = number(start["costs"])
    net = paise(gross - fees)
    entry, exit_price = amounts["BUY"] / qty, amounts["SELL"] / qty
    same = (
        entry == number(model["entry_price"])
        and exit_price == number(model["exit_price"])
        and fees == number(model["cost"])
    )
    if (
        fees < 0
        or paise(start["gross_pnl"]) != paise(gross)
        or paise(start["net_pnl"]) != net
        or (same and net != paise(model["net_pnl"]))
    ):
        issues.append("pnl")
    row.update(
        signal_to_start_s=start_ts - decision["as_of_ts"],
        start_to_fill_s=fills[0]["ts"] - start_ts,
        decision_quote=quote(decision),
        fill_quotes=[quote(f) for f in fills],
        model_next_open_entry=model["entry_price"],
        model_entry_ts=model["entry_ts"],
        entry_slippage=float(entry - number(model["entry_price"])),
        exit_slippage=float(number(model["exit_price"]) - exit_price),
        exit_ts=exit_ts,
        model_exit_ts=model["exit_ts"],
        exit_reason=start["exit_reason"],
        model_exit_reason=model["exit_reason"],
        costs_paise=paise(fees),
        model_costs_paise=paise(model["cost"]),
        net_paise=net,
        model_net_paise=paise(model["net_pnl"]),
        same_fills_and_costs=same,
    )


def compare_execution(events: Path, rms_snapshot: Path, backtest: Path) -> dict:
    verdicts = dict.fromkeys("ABCDE", "UNMEASURED")
    report = dict(
        verdicts=verdicts,
        promotion_allowed=False,
        rows=[],
        issues=[],
        failed_sessions=[],
        exclusions=[],
    )
    try:
        snapshot = json.loads(rms_snapshot.read_bytes())
        if snapshot.get("source") == SOURCE:
            report["issues"].append("incomplete Strategy API capture")
            report["capture_gaps"] = snapshot["gaps"]
            verdicts["E"] = "FAIL"
            return report
        tape = read_events(events)
        (meta,) = [e for e in tape if e["type"] == "metadata"]
        identity = {k: meta[k] for k in IDENTITY}
        manifest = json.loads((backtest / "manifest.json").read_bytes())
        strategy = meta["strategy_id"]
        (tested,) = [s for s in manifest["strategies"] if s["id"] == strategy]
        comparison = (backtest / "comparison.json").read_bytes()
        report.update(
            identity=identity,
            server_revision=snapshot["server_revision"],
            sdk_revision=snapshot["sdk_revision"],
            snapshots={
                p.name: sha256(p.read_bytes()).hexdigest()
                for p in (
                    events,
                    rms_snapshot,
                    backtest / "manifest.json",
                    backtest / "comparison.json",
                )
            },
        )
        if (
            not all(identity.values())
            or any(snapshot[k] != v for k, v in identity.items())
            or not snapshot["server_revision"]
            or not snapshot["sdk_revision"]
            or manifest["run_id"] != meta["origin_run_id"]
            or tested["fingerprint"] != meta["config_fingerprint"]
            or sha256(comparison).hexdigest() != manifest["comparison_sha256"]
            or manifest["evidence_complete"] is not True
            or snapshot["complete"] is not True
            or snapshot.get("gaps")
        ):
            raise ValueError("incomplete or mismatched release")
        groups = ("runs", "orders", "fills", "positions", "events")
        if any(not isinstance(snapshot[k], list) for k in groups):
            raise ValueError("missing evidence")
        if (
            meta["purpose"] != "sandbox"
            or snapshot["owner"] != "hosted"
            or any(
                r["owner"] != "hosted" or r["mode"] != "sandbox"
                for r in snapshot["runs"]
            )
        ):
            report["issues"].append("ownership or purpose mismatch")
        if snapshot["mode"] != "sandbox" or any(
            r.get("mode", "sandbox") != "sandbox" for g in groups for r in snapshot[g]
        ):
            report["issues"].append("non-sandbox activity")
        if any(e["type"] == "halt" or e.get("alerts") for e in tape) or any(
            e.get("owned") is not True or e.get("resolved") is not True
            for e in snapshot["events"]
        ):
            report["issues"].append("halt or unowned intervention")
        decisions = index(
            [e for e in tape if e["type"] == "decision" and e["signal"]], "decision_id"
        )
        acks = index([e for e in tape if e["type"] == "ack"], "decision_id")
        gates = index([e for e in tape if e["type"] == "gate"], "decision_id")
        starts = index(snapshot["runs"], "decision_id")
        models = index(
            json.loads(comparison)["strategies"][strategy]["trades"], "decision_id"
        )
        sessions = {ts_to_ist_date(e["ts"]) for e in tape if e["type"] == "decision"}
        for did in list(models):
            if models[did]["session_date"] not in sessions:
                report["exclusions"].append(
                    dict(decision_id=did, reason="outside tape sessions")
                )
                del models[did]
        keys = {key(r) for r in starts.values()}
        if len(keys) != len(starts):
            report["issues"].append("duplicate run")
        for g in groups[1:]:
            for r in snapshot[g]:
                if key(r) not in keys:
                    report["issues"].append(
                        f"orphan {g} {key(r)} {r.get('order_id', '')}"
                    )
        for did in sorted(
            decisions.keys()
            | gates.keys()
            | acks.keys()
            | starts.keys()
            | models.keys()
        ):
            sides = dict(decision=decisions, ack=acks, model=models, start=starts)
            row = dict(
                decision_id=did,
                issues=[],
                missing=[k for k, v in sides.items() if did not in v],
            )
            if did in gates:
                row["gate"] = gates[did]["status"]
                row["issues"].append("gated decision")
            report["rows"].append(row)
            if did in starts:
                row.update(
                    rms_strategy_id=key(starts[did])[0], rms_run_id=key(starts[did])[1]
                )
            if row["missing"]:
                row["issues"].append("unlinked")
            else:
                records = {
                    g: [r for r in snapshot[g] if key(r) == key(starts[did])]
                    for g in groups[1:]
                }
                compare_trade(
                    row, decisions[did], acks[did], models[did], starts[did], records
                )
            if row["issues"]:
                report["issues"].append(did)
        report["counts"] = dict(
            signals=len(decisions),
            acknowledgements=len(acks),
            model_trades=len(models),
            runs=len(starts),
        )
        if report["issues"]:
            report["failed_sessions"] = sorted(
                sessions | {r["session_date"] for r in starts.values()}
            )
            verdicts["E"] = "FAIL"
            if any("contract" in r["issues"] for r in report["rows"]):
                verdicts["D"] = "FAIL"
        elif starts:
            verdicts["D"] = verdicts["E"] = "PASS"
        json.dumps(report, allow_nan=False)
    except FileNotFoundError:
        report["issues"].append("missing evidence file")
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        DecimalException,
        ArithmeticError,
        OSError,
    ):
        verdicts["D"] = verdicts["E"] = "FAIL"
        report["issues"].append("invalid, duplicate or incomplete evidence")
    return report


def run(events: Path, rms: Path, run: Path, out: Path) -> int:
    if out.exists() or not run.is_dir():
        return 2
    result = compare_execution(events, rms, run)
    try:
        payload = json.dumps(result, indent=2, allow_nan=False)
        out.mkdir(parents=True)
        (out / "qualification.json").write_text(payload, encoding="utf-8")
        lines = ["# Offline execution comparison", "", "No promotion authority.", ""]
        lines.extend(f"- {k} — {v}" for k, v in result["verdicts"].items())
        lines.extend(["", "## Evidence and differences", "", "```json", payload, "```"])
        (out / "report.md").write_text("\n".join(lines), encoding="utf-8")
    except (ValueError, OSError):
        return 2
    return 0 if result["verdicts"]["E"] == "PASS" else 1
