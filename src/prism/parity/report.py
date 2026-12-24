"""Offline comparison. A matched strike alone never proves full contract parity."""

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from prism.core.decisions import ts_to_ist_date
from prism.core.registry import (
    load_strategy_registry,
    release_contract,
    strategy_fingerprint,
)
from prism.hosted.evidence import read_events
from prism.core.context import compute_decision_id
from prism.parity.replay import replay


def compare_decisions(expected, observed):
    def keyed(rows):
        return {r["ts"]: {k: r[k] for k in ("ts", "as_of_ts", "signal")} for r in rows}

    left, right = keyed(expected), keyed(observed)
    if len(left) != len(expected) or len(right) != len(observed):
        raise ValueError("duplicate decision")
    rows = []
    for ts in sorted(left.keys() | right.keys()):
        a, b = left.get(ts), right.get(ts)
        if a == b:
            change = "match"
        elif not a or not b:
            change = "missing" if a else "extra"
        elif bool(a["signal"]) != bool(b["signal"]):
            change = "suppression" if a["signal"] else "addition"
        else:
            change = "timing" if a["signal"] == b["signal"] else "signal"
        rows.append(
            dict(
                session=ts_to_ist_date(ts), ts=ts, expected=a, observed=b, change=change
            )
        )
    diffs = [r for r in rows if r["change"] != "match"]
    n = len(rows)
    return dict(
        denominator=n,
        matches=n - len(diffs),
        match_rate=(n - len(diffs)) / n if n else None,
        first_divergence=diffs[0]["ts"] if diffs else None,
        verdict="FAIL"
        if diffs
        else "PASS"
        if n and any(r["signal"] for r in expected)
        else "UNMEASURED",
        rows=rows,
    )


def compare_tapes(first: Path, second: Path, defn):
    """Compare historical or first-seen sources under one frozen rule."""
    a, b = read_events(first), read_events(second)
    report = compare_decisions(replay(a, defn), replay(b, defn))

    def candles(events):
        return {
            r["ts"]: [
                r[k] for k in ("open", "high", "low", "close", "volume", "warmup")
            ]
            for r in events
            if r["type"] == "bar"
        }

    x, y = candles(a), candles(b)
    times = sorted(x.keys() | y.keys())
    differences = [t for t in times if x.get(t) != y.get(t)]
    report.update(
        first_input_difference=next(iter(differences), None),
        differing_inputs=differences,
        candle_count=len(times),
        candle_match_rate=1 - len(differences) / len(times),
    )
    return report


def _check_recorded_ticks(tape, symbol):
    """Independently aggregate SDK ticks in arrival order, excluding backfill."""
    minutes = {e["ts"] for e in tape if e["type"] == "bar" and e["warmup"] is False}
    ticks = {}
    closed = set()
    count = 0
    last_tick = None
    for event in tape:
        if event["type"] == "tick":
            stamp, price, receipt = (event[k] for k in ("ts", "price", "receipt_ts"))
            if not all(isfinite(x) and x > 0 for x in (stamp, price, receipt)):
                raise ValueError("Invalid recorded tick")
            minute = int(stamp // 60) * 60
            last_tick = event
            if minute in minutes and minute not in closed:
                # Feed deduplication keeps the first receipt for a price/timestamp.
                ticks.setdefault(minute, {}).setdefault((stamp, price), receipt)
        elif event["type"] == "bar" and event["warmup"] is False:
            ts = event["ts"]
            samples = ticks.pop(ts, {})
            if (
                not samples
                or last_tick is None
                or not ts + 60 <= last_tick["ts"] < ts + 120
                or last_tick["processing_ts"] != event["available_ts"]
            ):
                raise ValueError(f"Missing closing tick or samples at {ts}")
            prices = [price for _, price in samples]
            expected = dict(
                open=prices[0],
                high=max(prices),
                low=min(prices),
                close=prices[-1],
                first_receipt_ts=next(iter(samples.values())),
                last_receipt_ts=max(samples.values()),
                tick_count=len(samples),
                symbol=symbol,
                source="live",
                volume=0,
                volume_basis="unavailable",
            )
            if any(event.get(k) != v for k, v in expected.items()):
                raise ValueError(f"Recorded tick and bar mismatch at {ts}")
            count += len(samples)
            closed.add(ts)
    return dict(verified_bars=len(closed), unique_ticks=count)


def _verify_host(tape, report, rule, run, receipt, installed):
    metadata = [r for r in tape if r["type"] == "metadata"]
    if not metadata and receipt is None and installed is None:
        return
    if len(metadata) != 1 or metadata[0] is not tape[0]:
        raise ValueError("Expected one leading host metadata record")
    meta = metadata[0]
    identity = dict(
        origin_run_id=report["origin_run_id"],
        strategy_id=report["strategy"],
        config_fingerprint=report["config_fingerprint"],
    )
    if any(not v or meta.get(k) != v for k, v in identity.items()):
        raise ValueError("Recording belongs to another run or strategy")
    report.update(
        host_script_id=meta["host_script_id"], release_digest=meta["release_digest"]
    )
    if installed is not None and receipt is None:
        raise ValueError("Installed script requires a trusted release receipt")
    if receipt is not None:
        from prism.single_file import verify_single_file

        if installed is not None:
            if installed.stem != meta["host_script_id"]:
                raise ValueError("Installed script ID mismatch")
            release = verify_single_file(installed, receipt)
        else:
            release = json.loads(receipt.read_bytes())
        identity.update(
            sha256=meta["release_digest"],
            purpose=meta["purpose"],
            run_manifest_sha256=sha256(
                (run / "manifest.json").read_bytes()
            ).hexdigest(),
            comparison_sha256=sha256(
                (run / "comparison.json").read_bytes()
            ).hexdigest(),
        )
        if any(not v or release.get(k) != v for k, v in identity.items()):
            raise ValueError("Host receipt does not match recording and run")
        report["receipt_verified"] = True
        report["installed_verified"] = installed is not None
    if meta["bucket_clock"] == "sdk_timestamp":
        report["tick_check"] = _check_recorded_ticks(tape, rule.underlying)
    for row in tape:
        if row["type"] != "decision":
            continue
        expected = compute_decision_id(
            session_date=ts_to_ist_date(row["ts"]),
            strategy_id=rule.id,
            strategy_version=rule.version,
            config_fingerprint=report["config_fingerprint"],
            underlying=rule.underlying,
            bar_ts=row["ts"],
            direction=row["signal"]["direction"] if row["signal"] else 0,
        )
        if row.get("decision_id") != expected:
            raise ValueError("Host decision ID mismatch")


def run(
    run: Path,
    strategy: str,
    events: Path,
    out: Path,
    *,
    against: Path | None = None,
    receipt: Path | None = None,
    installed: Path | None = None,
) -> int:
    if out.exists() or not run.is_dir() or not events.is_file():
        return 2
    verdicts = dict.fromkeys("ABCDE", "UNMEASURED")
    report = dict(strategy=strategy, verdicts=verdicts, denominator=0, rows=[])
    try:
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        config = Path(manifest.get("config_path") or run / "strategy.yaml")
        if sha256(config.read_bytes()).hexdigest() != manifest["config_sha256"]:
            raise ValueError("configuration drift")
        matches = [
            s for s in load_strategy_registry(config).strategies if s.id == strategy
        ]
        if len(matches) != 1:
            return 2
        if manifest.get("strategies") is not None:
            (tested,) = [s for s in manifest["strategies"] if s["id"] == strategy]
            if (
                strategy_fingerprint(matches[0], manifest["execution"])
                != tested["fingerprint"]
            ):
                raise ValueError("strategy drift")
            if manifest.get("schema_version") == 3:
                contract = release_contract(matches[0], manifest["exit_mode"])
                if any(tested.get(k) != v for k, v in contract.items()):
                    raise ValueError("requirements drift")
            report["config_fingerprint"] = tested["fingerprint"]
        report["events_sha256"] = sha256(events.read_bytes()).hexdigest()
        report["origin_run_id"] = manifest.get("run_id")
        tape = read_events(events)
        _verify_host(tape, report, matches[0], run, receipt, installed)
        expected = replay(tape, matches[0])
        verdicts["A"] = "PASS"
        observed = [r for r in tape if r["type"] == "decision"]
        report["recorded_signals"] = sum(r["signal"] is not None for r in observed)
        result = compare_decisions(expected, observed)
        report.update(result)
        verdicts["C"] = result["verdict"]
        if against is not None:
            report["source_comparison"] = compare_tapes(events, against, matches[0])
            report["against_sha256"] = sha256(against.read_bytes()).hexdigest()
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        OverflowError,
        AttributeError,
    ) as exc:
        verdicts["C" if verdicts["A"] == "PASS" else "A"] = "FAIL"
        report["error"] = str(exc)
    out.mkdir(parents=True)
    (out / "report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf-8"
    )
    return 0 if verdicts["C"] == "PASS" else 1
