"""Offline qualification build gate. No run state or market access."""

from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time


def _digest(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def check_evidence(record: dict, evidence: dict) -> None:
    """Only admit complete paired observations. No inferred universal drift budget."""
    for key in (
        "purpose",
        "config_fingerprint",
        "run_manifest_sha256",
        "comparison_sha256",
        "gates",
    ):
        if record[key] != evidence[key]:
            raise ValueError(f"Different evidence binding: {key}")
    bars = evidence["bars"]
    count = bars["valid_pairs"]
    if (
        type(count) is not int
        or count <= 0
        or bars["matched"] != count
        or bars["missing"]
        or bars["extra"]
    ):
        raise ValueError("Incomplete paired candles")
    for side in ("left", "right"):
        src = bars[side]
        if (
            src["rows"] != count
            or src["duplicates"] != 0
            or src["source"]["instrument"] != "NIFTY"
            or src["source"]["exchange"] != "NSE_INDEX"
            or src["source"]["interval_s"] != 60
            or not _digest(src["source"]["sha256"])
        ):
            raise ValueError("Unverified snapshot coverage")
    if bars["left"]["source"]["source_kind"] == bars["right"]["source"]["source_kind"]:
        raise ValueError("Independent snapshot evidence required")
    if type(bars["exact_ohlc"]) is not int or not 0 <= bars["exact_ohlc"] <= count:
        raise ValueError("Invalid exact count")
    if bars["exact_ohlc"] != count:
        policy = evidence["reviewed_limits"]
        if not policy["sensitivity_review"] or policy["unexplained_decisions"] != 0:
            raise ValueError("Unreviewed signal drift")
        for field in ("open", "high", "low", "close"):
            maximum = bars[field]["absolute"]["max"]
            limit = policy[field]
            if (
                not all(
                    type(x) in (int, float) and math.isfinite(x)
                    for x in (maximum, limit)
                )
                or not 0 <= maximum <= limit
            ):
                raise ValueError(f"Outside reviewed {field} limit")
    if record["purpose"] == "sandbox":
        replay = evidence["replay"]
        if (
            replay["config_fingerprint"] != record["config_fingerprint"]
            or replay["origin_run_id"] != record["origin_run_id"]
            or not _digest(replay["events_sha256"])
            or type(replay["denominator"]) is not int
            or replay["denominator"] <= 0
            or replay["matches"] != replay["denominator"]
            or any(replay["verdicts"][key] != "PASS" for key in ("A", "C"))
            or type(evidence["contract_checks"]) is not int
            or evidence["contract_checks"] <= 0
            or evidence["contract_mismatches"] != 0
        ):
            raise ValueError("Replay or contract evidence incomplete")


def bind_qualification(record: dict, path: Path) -> None:
    from prism.hosted.policy import validate_qualification

    raw = path.read_bytes()
    q = json.loads(raw)
    if not isinstance(q, dict):
        raise ValueError("Invalid qualification")
    name = q.get("evidence_file")
    if not name or Path(name).name != name or (path.parent / name).is_symlink():
        raise ValueError("Expected adjacent evidence file")
    data = (path.parent / name).read_bytes()
    if sha256(data).hexdigest() != q["evidence_sha256"]:
        raise ValueError("Evidence digest mismatch")
    # Do not embed local paths, notes or arbitrary fields from an operator record.
    keys = (
        "purpose",
        "config_fingerprint",
        "run_manifest_sha256",
        "comparison_sha256",
        "issued_ts",
        "expires_ts",
        "evidence_sha256",
    )
    record["qualification"] = {key: q[key] for key in keys}
    record["qualification"]["gates"] = {
        k: q["gates"][k]
        for k in ("offline_4a", "historical", "A", "B", "C", "D")
        if k in q["gates"]
    }
    record["qualification_sha256"] = sha256(raw).hexdigest()
    validate_qualification(record, time.time())
    check_evidence(dict(record, gates=q["gates"]), json.loads(data))
