"""Approval for injected offline exercises only. Gate 1 remains on hold."""

from datetime import date
from math import isfinite
import re

from prism.core.decisions import ts_to_ist_date


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def _time(value):
    return type(value) in (int, float) and 0 < value < 253402214400 and isfinite(value)


def validate_qualification(release: dict, now_ts: float) -> str:
    if (
        not isinstance(release, dict)
        or release.get("offline_only") is not True
        or release.get("live_enabled") is not False
    ):
        raise ValueError("Offline exercises only")
    purpose = release.get("purpose")
    q = release.get("qualification")
    if (
        purpose not in ("observe", "sandbox")
        or not isinstance(q, dict)
        or q.get("purpose") != purpose
        or not _digest(q.get("evidence_sha256"))
        or not all(
            _digest(q.get(k)) and release.get(k) == q[k]
            for k in ("config_fingerprint", "run_manifest_sha256", "comparison_sha256")
        )
    ):
        raise ValueError("Missing or mismatched qualification evidence")
    if (
        not all(_time(t) for t in (q.get("issued_ts"), now_ts, q.get("expires_ts")))
        or not q["issued_ts"] <= now_ts < q["expires_ts"]
    ):
        raise ValueError("Invalid qualification window")
    required = ["offline_4a", "historical"]
    if purpose == "sandbox":
        if release.get("decision_status") != "CANDIDATE":
            raise ValueError("Sandbox requires candidate status")
        required.extend("ABCD")
    gates = q.get("gates")
    if not isinstance(gates, dict) or any(gates.get(k) != "PASS" for k in required):
        raise ValueError("Incomplete prior gates")
    return purpose


def check_host_policy(release: dict, approval: dict, now_ts: float) -> str:
    purpose = validate_qualification(release, now_ts)
    if not isinstance(approval, dict) or approval.get("live_enabled") is not False:
        raise ValueError("Missing approval or unsafe mode")
    dates = approval.get("permitted_dates")
    if (
        not isinstance(dates, list)
        or not all(
            isinstance(d, str) and date.fromisoformat(d).isoformat() == d for d in dates
        )
        or ts_to_ist_date(now_ts) not in dates
        or not _time(approval.get("expires_ts"))
        or now_ts >= approval["expires_ts"]
    ):
        raise ValueError("Approval expired or invalid date")
    keys = [
        "purpose",
        "config_fingerprint",
        "sha256",
        "host_script_id",
        "account_alias",
    ]
    if not _digest(release.get("sha256")) or not all(
        isinstance(release.get(k), str) and release[k].strip()
        for k in ("host_script_id", "account_alias")
    ):
        raise ValueError("Missing installed digest or host identity")
    if purpose == "sandbox":
        keys.extend(("rms_ids", "rms_config_digest"))
        for source in (release, approval):
            ids = source.get("rms_ids")
            if (
                not isinstance(ids, dict)
                or set(ids) != {"CE", "PE"}
                or not all(type(i) is int and i > 0 for i in ids.values())
                or ids["CE"] == ids["PE"]
                or not _digest(source.get("rms_config_digest"))
            ):
                raise ValueError("Invalid RMS binding")
    if any(release[k] != approval.get(k) for k in keys):
        raise ValueError("Unapproved digest or host binding")
    return purpose
