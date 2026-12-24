"""One-day NIFTY publication study. Only loopback ping and broker history are used."""

import argparse
from dataclasses import asdict
from datetime import date, datetime, time as tod
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
import time

import httpx
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from prism.credentials import load_openalgo  # noqa: E402
from prism.core.context import build_session_context  # noqa: E402
from prism.core.decisions import IST  # noqa: E402
from prism.core.registry import load_strategy_registry, resolve_rule  # noqa: E402

CONFIG = ROOT / "config/strategies.yaml"
WINDOWS = {"open": (9, 16), "midday": (11, 53), "late": (14, 40)}
OFFSETS = (0.05, 0.85, 1.8, 2.8, 4.1, 7, 15, 35)
FIELDS = ("open", "high", "low", "close", "volume")
DEADLINE = 5.0


def epoch(day, hour, minute):
    return int(datetime.combine(day, tod(hour, minute), IST).timestamp())


def stamp(t):
    return datetime.fromtimestamp(t, IST).isoformat()


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


class History:
    def __init__(self, client, credentials, day):
        self.client = client
        self.host = credentials.host.rstrip("/")
        self.key = credentials.api_key
        self.day = day.isoformat()
        self.calls = 0

    def post(self, route, **params):
        if route not in ("ping", "history"):
            raise ValueError("read-only probe")
        self.calls += 1
        response = self.client.post(
            self.host + "/api/v1/" + route, json=dict(apikey=self.key, **params)
        )
        response.raise_for_status()
        data = response.json()
        if data.get("status") != "success":
            raise ValueError("API error")
        return data["data"]

    def verify(self):
        if self.post("ping")["broker"] != "dhan":
            raise ValueError("expected Dhan")

    def fetch(self):
        return self.post(
            "history",
            symbol="NIFTY",
            exchange="NSE_INDEX",
            interval="1m",
            source="api",
            start_date=self.day,
            end_date=self.day,
        )


def closed(rows, start, close):
    """Keep only the requested prefix, with no forming or post-close rows."""
    bars = {}
    if not isinstance(rows, list):
        raise ValueError("history shape")
    for row in rows:
        ts = row["timestamp"]
        if type(ts) is not int or ts % 60 or not start <= ts <= start + 375 * 60:
            raise ValueError("timestamp convention")
        if ts >= close:
            continue
        values = [row[k] for k in FIELDS]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
            raise ValueError("invalid price")
        o, h, low, c, v = values
        if ts in bars or not (0 < low <= min(o, c) <= max(o, c) <= h and v >= 0):
            raise ValueError("duplicate or corrupt candle")
        bars[ts] = dict(ts=ts, **dict(zip(FIELDS, map(float, values))))
    return [bars[t] for t in sorted(bars)]


def evaluate(prefix, close, rules):
    frame = pd.DataFrame(prefix)
    result = {}
    for rule in rules:
        ctx = build_session_context(
            frame,
            stamp(close)[:10],
            as_of_ts=close,
            strike_step=rule.definition.strike_step,
        )
        decision = rule.evaluate_context(ctx)
        signal = next((asdict(s) for s in decision.signals if s.ts == close - 60), None)
        result[rule.id] = dict(ready=decision.ready, signal=signal)
    return result


def fingerprint(bars):
    return sha256(json.dumps(bars, sort_keys=True).encode()).hexdigest()


def sample(
    api, start, close, rules, now=time.time, sleep=time.sleep, monotonic=time.monotonic
):
    attempts = []
    prefixes = {}
    last_send = -math.inf
    for offset in OFFSETS:
        target = close + offset
        if now() > target + 0.4 or target - last_send < 0.7:
            continue
        sleep(max(0, target - now()))
        sent = now()
        if sent < close or sent > target + 0.4 or sent - last_send < 0.65:
            continue
        last_send = sent
        tick = monotonic()
        item = dict(offset=offset, send_s=sent - close)
        attempts.append(item)
        try:
            rows = api.fetch()
            received = now()
            elapsed = monotonic() - tick
            item.update(received_s=received - close, roundtrip_s=elapsed)
            if abs(received - sent - elapsed) > 0.15:
                item["error"] = "clock_jump"
                continue
            prefix = closed(rows, start, close)
            if not prefix or prefix[-1]["ts"] != close - 60:
                item["missing"] = True
                continue
            item["bar"] = prefix[-1]
            if len(prefix) != (close - start) // 60:
                item["error"] = "prefix_gap"
                continue
            key = fingerprint(prefix)
            item["prefix"] = key
            if key not in prefixes:
                signals = evaluate(prefix, close, rules)
                item["decision_s"] = now() - close
                prefixes[key] = dict(bars=prefix, decisions=signals)
        except httpx.HTTPStatusError as exc:
            item["error"] = exc.response.status_code
            if item["error"] in (401, 403, 429):
                break
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            item["error"] = type(exc).__name__
    return dict(
        close=close, close_ist=stamp(close), attempts=attempts, prefixes=prefixes
    )


def summary(sample, reference, rules):
    close = sample["close"]
    attempts = sample["attempts"]
    valid = [x for x in attempts if "prefix" in x and "error" not in x]
    result = dict(
        close_ist=stamp(close),
        attempts=len(attempts),
        errors=[x["error"] for x in attempts if "error" in x],
        missing_responses=sum(x.get("missing", False) for x in attempts),
    )
    if not valid:
        return dict(result, outcome="unobserved")
    first = valid[0]
    result.update(
        first_received_s=first["received_s"],
        decision_ready_s=first["decision_s"],
        first_roundtrip_s=first["roundtrip_s"],
        revisions=sum(a["prefix"] != b["prefix"] for a, b in zip(valid, valid[1:])),
    )
    if not reference:
        return dict(result, outcome="no_reference")
    final = [r for r in reference if r["ts"] < close]
    final_key = fingerprint(final)
    original = sample["prefixes"][first["prefix"]]
    signals = evaluate(final, close, rules)
    result.update(
        first_bar_matches=first["bar"] == final[-1],
        first_prefix_matches=first["prefix"] == final_key,
        signal_changes=[k for k in signals if signals[k] != original["decisions"][k]],
        positive_signals=[k for k in signals if signals[k]["signal"]],
    )
    stable = None
    for item in reversed(attempts):
        if item.get("prefix") != final_key or "error" in item:
            break
        stable = item["received_s"]
    result["observed_stable_from_s"] = stable
    usable = (
        first["decision_s"] <= DEADLINE
        and first["prefix"] == final_key
        and not result["signal_changes"]
        and not result["revisions"]
        and not result["errors"]
        and stable == first["received_s"]
        and attempts[-1]["offset"] == OFFSETS[-1]
    )
    return dict(result, outcome="within_budget" if usable else "review")


def report(out, day, rules, reference):
    results = []
    for label, window in WINDOWS.items():
        for i in range(20):
            close = epoch(day, *window) + 60 * i
            path = out / f"{close}.json"
            row = (
                summary(json.loads(path.read_bytes()), reference, rules)
                if path.exists()
                else dict(close_ist=stamp(close), outcome="not_sampled")
            )
            results.append(dict(window=label, **row))
    stats = {}
    for metric in (
        "first_received_s",
        "decision_ready_s",
        "observed_stable_from_s",
        "first_roundtrip_s",
    ):
        values = pd.Series(
            [r[metric] for r in results if r.get(metric) is not None], dtype=float
        )
        stats[metric] = dict(
            count=len(values),
            p95=values.quantile(0.95) if len(values) else None,
            p99=values.quantile(0.99) if len(values) else None,
        )
    successes = sum(r["outcome"] == "within_budget" for r in results)
    assessment = "INCOMPLETE"
    if reference and all("first_received_s" in r for r in results):
        assessment = (
            "CANDIDATE_FOR_MORE_TESTING" if successes == len(results) else "REVIEW"
        )
    write(
        out / "report.json",
        dict(
            day=str(day),
            provider="dhan",
            source="api",
            expected=len(results),
            within_budget=successes,
            assessment=assessment,
            changed_decisions=sum(len(r.get("signal_changes", [])) for r in results)
            if reference
            else None,
            positive_signals={
                rule.id: sum(rule.id in r.get("positive_signals", []) for r in results)
                for rule in rules
            }
            if reference
            else None,
            deadline_s=DEADLINE,
            reference_available=bool(reference),
            replacement_approved=False,
            stats=stats,
            minutes=results,
        ),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--phase", choices=[*WINDOWS, "reference", "check"], required=True
    )
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    day, phase = args.day, args.phase
    out = args.out / day.isoformat()
    out.mkdir(exist_ok=True, parents=True)
    status = out / (phase + ".json")
    if status.exists():
        raise SystemExit("Existing observation preserved")
    start = epoch(day, 9, 15)
    end = start + 375 * 60
    info = dict(
        phase=phase,
        started=stamp(time.time()),
        config_sha256=sha256(CONFIG.read_bytes()).hexdigest(),
    )
    rules = [
        resolve_rule(r)
        for r in load_strategy_registry(CONFIG).strategies
        if r.kind in ("orb", "ema")
    ]
    reference = None
    try:
        if phase in WINDOWS:
            first = epoch(day, *WINDOWS[phase])
            if not first - 180 <= time.time() < first + 20 * 60:
                raise ValueError("outside sampling window")
        elif time.time() < end + 300:
            raise ValueError("too early for reference")
        with httpx.Client(timeout=6, trust_env=False, follow_redirects=False) as client:
            api = History(client, load_openalgo(), day)
            api.verify()
            info["broker"] = "dhan"
            if phase in WINDOWS:
                for i in range(20):
                    close = first + i * 60
                    if i and i % 5 == 0:
                        api.verify()
                    capture = sample(api, start, close, rules)
                    write(out / f"{close}.json", capture)
                    if any(
                        a.get("error") in (401, 403, 429) for a in capture["attempts"]
                    ):
                        raise ValueError("history refused")
            else:
                reference = closed(api.fetch(), start, end)
                if len(reference) != 375:
                    reference = None
                    raise ValueError("incomplete reference")
                info["rows"] = len(reference)
                info["sha256"] = fingerprint(reference)
                if phase == "reference":
                    for label in WINDOWS:
                        prior = out / (label + ".json")
                        if (
                            prior.exists()
                            and json.loads(prior.read_bytes())["config_sha256"]
                            != info["config_sha256"]
                        ):
                            reference = None
                            raise ValueError("configuration drift")
                    write(out / "reference-bars.json", reference)
            info["calls"] = api.calls
            info["status"] = "completed"
    except Exception as exc:
        info["status"] = "failed"
        info["reason"] = (
            str(exc)
            if type(exc) is ValueError
            and str(exc)
            in (
                "outside sampling window",
                "too early for reference",
                "incomplete reference",
                "configuration drift",
                "history refused",
                "expected Dhan",
            )
            else type(exc).__name__
        )
        raise SystemExit(info["reason"]) from None
    finally:
        info["finished"] = stamp(time.time())
        write(status, info)
        if phase != "check":
            report(out, day, rules, reference)
    print(json.dumps(info))


if __name__ == "__main__":
    main()
