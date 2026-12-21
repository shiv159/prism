"""Gated 7-slot March 2026 Dhan preflight runner and expiry registry template generator.

Retained probe constraints (see docs/superpowers/plans/2026-12-21-option-b-lite.md):
- Separate 7-slot persistent ledger, zero retries, reserve-before-send.
- Market-hours guard (weekdays 08:55-16:00 IST inclusive) with NO override.
- Order 2 (March 2 & March 30 WEEK/1 vs MONTH/1) stays BLOCKED until dated NSE
  evidence is supplied.
- Order 3 (March 9 NFO clock) stays OMITTED unless an eligible historical clock
  security ID is explicitly resolved.
- Never writes to market.duckdb and never logs credentials.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import csv
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import duckdb
import httpx

from prism.credentials import DhanCreds
from prism.data.contract_planner import ExpiryVerification, RegistryKey, load_expiry_registry
from prism.data.downloader import (
    ALLOWED_ENDPOINTS,
    _check_market_hours,
    _extract_error_info,
    _normalize_ts_list,
    _params_hash,
)
from prism.lock import FileLock

IST = timezone(timedelta(hours=5, minutes=30))
MAX_PREFLIGHT_REQUESTS = 7
EXPECTED_REGULAR_MINUTES = 375
_BASE_URL = "https://api.dhan.co/v2/charts/"


def _expected_day_minutes(day_iso: str) -> list[int]:
    d = date.fromisoformat(day_iso)
    base = int(datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
    return [base + i * 60 for i in range(EXPECTED_REGULAR_MINUTES)]


def _has_dated_evidence(
    day_iso: str,
    evidence_map: Mapping[RegistryKey, ExpiryVerification],
) -> bool:
    for (sess, und, _flag, code), rec in evidence_map.items():
        if sess == day_iso and und == "NIFTY" and code == 1 and rec.verification_status == "VERIFIED":
            return True
    return False


def _preflight_request_payload(slot: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if slot["route"] == "intraday":
        return (
            _BASE_URL + "intraday",
            {
                "securityId": str(slot["security_id"]),
                "exchangeSegment": str(slot["exchange_segment"]),
                "instrument": str(slot["instrument"]),
                "interval": "1",
                "fromDate": slot["day"],
                "toDate": slot["end"],
                "oi": "false",
            },
        )
    if slot["route"] == "rollingoption":
        return (
            _BASE_URL + "rollingoption",
            {
                "securityId": str(slot["security_id"]),
                "exchangeSegment": "NSE_FNO",
                "instrument": "OPTIDX",
                "interval": "1",
                "fromDate": slot["day"],
                "toDate": slot["end"],
                "expiryFlag": slot["expiry_flag"],
                "expiryCode": str(slot["expiry_code"]),
                "strike": "ATM",
                "drvOptionType": "CALL",
                "requiredData": ["open", "high", "low", "close", "volume", "strike", "spot", "iv", "oi"],
            },
        )
    raise ValueError(f"Unsupported preflight route: {slot['route']!r}")


def build_preflight_plan(
    *,
    dated_evidence: Iterable[ExpiryVerification | Mapping[str, Any]] | Path | str | None = None,
    clock_security_id: str | None = None,
    clock_instrument: str = "FUTIDX",
) -> list[dict[str, Any]]:
    """Build the 7-slot equal-date March 2026 preflight plan with evidence gates."""
    evidence_map = load_expiry_registry(dated_evidence) if dated_evidence is not None else {}

    slots: list[dict[str, Any]] = [
        {
            "slot": 1,
            "order": 1,
            "purpose": "equal_date_spot_probe",
            "route": "intraday",
            "security_id": "13",
            "exchange_segment": "IDX_I",
            "instrument": "INDEX",
            "day": "2026-03-09",
            "end": "2026-03-09",
            "status": "READY",
            "blocked_reason": None,
        },
        {
            "slot": 2,
            "order": 1,
            "purpose": "equal_date_rolling_probe",
            "route": "rollingoption",
            "security_id": "13",
            "expiry_flag": "WEEK",
            "expiry_code": 1,
            "day": "2026-03-09",
            "end": "2026-03-09",
            "status": "READY",
            "blocked_reason": None,
        },
    ]

    slot_num = 3
    for day_iso in ("2026-03-02", "2026-03-30"):
        unlocked = _has_dated_evidence(day_iso, evidence_map)
        for flag in ("WEEK", "MONTH"):
            slots.append(
                {
                    "slot": slot_num,
                    "order": 2,
                    "purpose": f"expiry_disambiguation_{day_iso}_{flag}",
                    "route": "rollingoption",
                    "security_id": "13",
                    "expiry_flag": flag,
                    "expiry_code": 1,
                    "day": day_iso,
                    "end": day_iso,
                    "status": "READY" if unlocked else "BLOCKED",
                    "blocked_reason": None if unlocked else f"missing_dated_evidence:{day_iso}",
                }
            )
            slot_num += 1

    if clock_security_id:
        slots.append(
            {
                "slot": 7,
                "order": 3,
                "purpose": "nfo_clock_probe",
                "route": "intraday",
                "security_id": str(clock_security_id).strip(),
                "exchange_segment": "NSE_FNO",
                "instrument": str(clock_instrument).strip().upper(),
                "day": "2026-03-09",
                "end": "2026-03-09",
                "status": "READY",
                "blocked_reason": None,
            }
        )
    else:
        slots.append(
            {
                "slot": 7,
                "order": 3,
                "purpose": "nfo_clock_probe",
                "route": "intraday",
                "security_id": None,
                "exchange_segment": "NSE_FNO",
                "instrument": clock_instrument,
                "day": "2026-03-09",
                "end": "2026-03-09",
                "status": "OMITTED",
                "blocked_reason": "unresolved_nfo_clock_source",
            }
        )

    return slots


def _compare_march9_cache(
    cache_db: Path,
    spot_series: dict[str, Any] | None,
    opt_series: dict[str, Any] | None,
) -> dict[str, Any]:
    out = {
        "spot_overlap_rows": 0,
        "spot_overlap_matched": 0,
        "option_overlap_rows": 0,
        "option_overlap_matched": 0,
    }
    if not cache_db.is_file():
        return out
    with duckdb.connect(str(cache_db.resolve(strict=True)), read_only=True) as con:
        if spot_series is not None:
            rows = con.execute(
                "SELECT ts, open, high, low, close FROM index_1m WHERE underlying = 'NIFTY'"
            ).fetchall()
            cached_spot = {int(r[0]): tuple(float(x) for x in r[1:]) for r in rows}
            ts_list = spot_series.get("timestamp", [])
            for idx, ts in enumerate(ts_list):
                if int(ts) not in cached_spot:
                    continue
                out["spot_overlap_rows"] += 1
                got = (
                    float(spot_series["open"][idx]),
                    float(spot_series["high"][idx]),
                    float(spot_series["low"][idx]),
                    float(spot_series["close"][idx]),
                )
                if all(abs(a - b) <= 1e-4 for a, b in zip(got, cached_spot[int(ts)])):
                    out["spot_overlap_matched"] += 1
        if opt_series is not None:
            rows = con.execute(
                """
                SELECT ts, strike, open, high, low, close
                FROM opt_rolling_1m
                WHERE underlying = 'NIFTY' AND expiry_flag = 'WEEK' AND expiry_code = 1
                  AND rel_strike = 0 AND opt_type = 'CE'
                """
            ).fetchall()
            cached_opt = {int(r[0]): tuple(float(x) for x in r[1:]) for r in rows}
            ts_list = opt_series.get("timestamp", [])
            for idx, ts in enumerate(ts_list):
                if int(ts) not in cached_opt:
                    continue
                out["option_overlap_rows"] += 1
                got = (
                    float(opt_series["strike"][idx]),
                    float(opt_series["open"][idx]),
                    float(opt_series["high"][idx]),
                    float(opt_series["low"][idx]),
                    float(opt_series["close"][idx]),
                )
                if all(abs(a - b) <= 1e-4 for a, b in zip(got, cached_opt[int(ts)])):
                    out["option_overlap_matched"] += 1
    return out


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
        fh.flush()


def run_preflight(
    creds: DhanCreds,
    plan: list[dict[str, Any]],
    ledger_dir: Path | str,
    *,
    max_requests: int = MAX_PREFLIGHT_REQUESTS,
    transport: httpx.BaseTransport | None = None,
    now_ist: datetime | None = None,
    cache_db: Path | None = None,
    allow_live: bool = False,
) -> dict[str, Any]:
    """Execute READY slots in a separate 7-slot ledger with zero retries and no market-hours override."""
    if not (1 <= max_requests <= MAX_PREFLIGHT_REQUESTS):
        raise ValueError(f"max_requests must be in 1..{MAX_PREFLIGHT_REQUESTS}, got {max_requests}")
    if len(plan) > MAX_PREFLIGHT_REQUESTS:
        raise ValueError(f"Preflight plan exceeds hard cap {MAX_PREFLIGHT_REQUESTS}")
    if transport is None and not allow_live:
        raise PermissionError("Live preflight requests require allow_live=True")

    # This preflight has no market-hours override.
    _check_market_hours(now_ist, allow_market_hours=False)

    out_dir = Path(ledger_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / "preflight-ledger.jsonl"
    lock_path = out_dir / "preflight.lock"

    attempted = 0
    skipped_blocked = 0
    skipped_omitted = 0
    stopped_reason: str | None = None
    outcomes: list[dict[str, Any]] = []
    spot_m9: dict[str, Any] | None = None
    opt_m9: dict[str, Any] | None = None

    with FileLock(lock_path):
        if ledger_path.exists() and ledger_path.stat().st_size:
            raise ValueError("Preflight ledger already used. Review the reserved requests before a new run.")
        for slot in plan:
            if slot["status"] == "BLOCKED":
                skipped_blocked += 1
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "BLOCKED", "reason": slot["blocked_reason"]})
                continue
            if slot["status"] == "OMITTED":
                skipped_omitted += 1
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "OMITTED", "reason": slot["blocked_reason"]})
                continue
            if attempted >= max_requests:
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "BUDGET_REACHED"})
                continue

            _check_market_hours(now_ist, allow_market_hours=False)
            endpoint, body = _preflight_request_payload(slot)
            if endpoint not in ALLOWED_ENDPOINTS:
                raise ValueError(f"Blocked non-historical endpoint: {endpoint}")

            attempted += 1
            p_hash = _params_hash(endpoint, body)
            _append_jsonl(
                ledger_path,
                {"event": "RESERVED", "slot": slot["slot"], "endpoint": endpoint, "params_hash": p_hash},
            )
            headers = {
                "access-token": creds.access_token,
                "client-id": creds.client_id,
                "Content-Type": "application/json",
            }
            try:
                with httpx.Client(transport=transport, trust_env=False, timeout=10.0) as client:
                    resp = client.post(endpoint, headers=headers, json=body)
            except httpx.HTTPError as exc:
                reason = f"transport_error:{type(exc).__name__}"
                _append_jsonl(ledger_path, {"event": "FAILED", "slot": slot["slot"], "reason": reason})
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "FAIL", "reason": reason})
                stopped_reason = reason
                break

            if resp.status_code != 200:
                code, msg = _extract_error_info(resp, creds)
                reason = f"http_{resp.status_code}:{code or msg or 'error'}"
                _append_jsonl(ledger_path, {"event": "FAILED", "slot": slot["slot"], "reason": reason})
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "FAIL", "reason": reason})
                stopped_reason = reason
                break

            payload = resp.json()
            series = (
                (payload.get("data") or {}).get("ce")
                if slot["route"] == "rollingoption"
                else payload
            )
            if not isinstance(series, dict) or not series.get("timestamp"):
                reason = "empty_or_invalid_series"
                _append_jsonl(ledger_path, {"event": "FAILED", "slot": slot["slot"], "reason": reason})
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "FAIL", "reason": reason})
                stopped_reason = reason
                break

            norm_ts = _normalize_ts_list(series["timestamp"])
            expected = _expected_day_minutes(slot["day"])
            if norm_ts != expected:
                reason = f"unexpected_grid_count:{len(norm_ts)}_expected:{len(expected)}"
                _append_jsonl(ledger_path, {"event": "FAILED", "slot": slot["slot"], "reason": reason})
                outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "FAIL", "reason": reason})
                stopped_reason = reason
                break

            _append_jsonl(
                ledger_path,
                {"event": "OK", "slot": slot["slot"], "rows": len(norm_ts), "params_hash": p_hash},
            )
            outcomes.append({"slot": slot["slot"], "purpose": slot["purpose"], "outcome": "PASS", "rows": len(norm_ts)})
            if slot["slot"] == 1:
                spot_m9 = series
            elif slot["slot"] == 2:
                opt_m9 = series

    cache_comparison = _compare_march9_cache(cache_db, spot_m9, opt_m9) if cache_db is not None else None
    if cache_comparison and stopped_reason is None:
        for name, series in (("spot", spot_m9), ("option", opt_m9)):
            rows = cache_comparison[f"{name}_overlap_rows"]
            if series and (not rows or rows != cache_comparison[f"{name}_overlap_matched"]):
                stopped_reason = f"{name}_cache_mismatch"
                break
    summary = {
        "status": "PASS" if stopped_reason is None else "FAIL",
        "attempted": attempted,
        "skipped_blocked": skipped_blocked,
        "skipped_omitted": skipped_omitted,
        "max_requests": max_requests,
        "stopped_reason": stopped_reason,
        "outcomes": outcomes,
        "cache_comparison": cache_comparison,
    }
    (out_dir / "preflight-report.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def write_expiry_registry_template(
    out_path: Path | str,
    sessions: Iterable[date],
    *,
    underlying: str = "NIFTY",
) -> Path:
    """Write an UNVERIFIED expiry registry CSV template (never guesses or infers expiries)."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "session_ist",
        "underlying",
        "expiry_flag",
        "expiry_code",
        "verified_expiry",
        "verification_status",
        "evidence_source",
        "evidence_ref",
    ]
    with target.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        for day in sessions:
            for flag in ("WEEK", "MONTH"):
                writer.writerow([day.isoformat(), underlying.upper(), flag, 1, "", "UNVERIFIED", "", ""])
    return target
