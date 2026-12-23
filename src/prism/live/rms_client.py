"""Bounded OpenAlgo Strategy RMS client with strict config, fill, and ownership checks (Task 6).

Only sandbox starts mutate RMS. No retries on uncertain submissions. Converts fractional thresholds to
RMS percentages exactly once at this boundary via ``to_rms_percent``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Literal

import httpx

from prism.core.decisions import IST
from prism.core.registry import StrategyDefinition, to_rms_percent

_IDLE_STATUSES = frozenset({"idle", "stopped", "flat", "completed"})
_PENDING_STATUSES = frozenset({"OPEN", "PENDING", "ACCEPTED", "TRIGGER PENDING", "VALIDATION PENDING", "NEW"})
_ALLOWED_EXPIRY_POLICIES = frozenset({"nearest", "nearest_verified", "current", "near"})


class RmsError(RuntimeError):
    """Base error for Strategy RMS client failures."""


class RmsValidationError(RmsError):
    """Raised when RMS configuration, response shape, or history completeness fails."""


class RmsOwnershipError(RmsError):
    """Raised when an RMS strategy's active mode or run ID no longer matches ownership."""


def _offset_to_rms_label(offset: int) -> str:
    if offset == 0:
        return "ATM"
    if offset > 0:
        return f"OTM{offset}"
    return f"ITM{abs(offset)}"


def _parse_utc_instant(raw: Any) -> datetime:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise RmsValidationError(f"Malformed UTC timestamp in RMS response: {raw!r}")


def filter_runs_by_ist_date(
    runs: list[dict[str, Any]],
    *,
    ist_date: str,
    mode: str = "sandbox",
) -> list[dict[str, Any]]:
    """Normalize UTC run timestamps to IST before filtering by session date and mode."""
    target_mode = str(mode).strip().lower()
    out: list[dict[str, Any]] = []
    for run in runs:
        if str(run.get("mode", "")).strip().lower() != target_mode:
            continue
        ts_raw = run.get("started_at") or run.get("created_at") or run.get("timestamp")
        if ts_raw is None:
            raise RmsValidationError(f"RMS run missing timestamp: {run.get('run_id')!r}")
        dt_ist = _parse_utc_instant(ts_raw).astimezone(IST)
        if dt_ist.date().isoformat() == str(ist_date):
            out.append(run)
    return out


def _check_finite_num(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or raw is None:
        raise RmsValidationError(f"{label} must be a finite number, got {raw!r}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise RmsValidationError(f"{label} must be numeric, got {raw!r}") from exc
    if not math.isfinite(val):
        raise RmsValidationError(f"{label} must be finite, got {raw!r}")
    return val


def validate_pair_config(
    ce_status: dict[str, Any],
    pe_status: dict[str, Any],
    cfg: StrategyDefinition,
    *,
    ce_rms_id: int,
    pe_rms_id: int,
    require_idle: bool = True,
) -> dict[str, Any]:
    """Validate both distinct CE/PE Strategy RMS definitions against Phase 1 settings."""
    if int(ce_rms_id) == int(pe_rms_id):
        raise RmsValidationError("CE and PE RMS strategy IDs must be distinct")

    expected_sl = float(to_rms_percent(cfg.option_sl_pct))
    expected_tgt = float(to_rms_percent(cfg.option_target_pct))
    expected_mtm = float(cfg.overall_sl_mtm)
    expected_offset = _offset_to_rms_label(int(cfg.strike_offset))

    for label, expected_id, expected_side, st in (
        ("CE", int(ce_rms_id), "CE", ce_status),
        ("PE", int(pe_rms_id), "PE", pe_status),
    ):
        if not isinstance(st, dict):
            raise RmsValidationError(f"{label} RMS status missing object payload")
        if st.get("strategy_id", st.get("id")) != expected_id:
            raise RmsValidationError(f"{label} RMS strategy_id mismatch: got {st.get('strategy_id')!r}")
        if st.get("live_enabled") is not False:
            raise RmsValidationError(f"{label} RMS live_enabled must be false")
        # Native Strategy status has a scheduler object and a per-run mode.
        native = "id" in st and "current_run_id" in st
        if native:
            scheduler = st.get("scheduler") or {}
            if not isinstance(scheduler, dict) or scheduler.get("enabled"):
                raise RmsValidationError(f"{label} RMS scheduler must be off")
        else:
            if st.get("mode") != "sandbox":
                raise RmsValidationError(f"{label} RMS mode must be sandbox")
            for flag in ("schedule_enabled", "external_trigger_enabled", "trailing_enabled", "reentry_enabled"):
                if st.get(flag) is not False:
                    raise RmsValidationError(f"{label} RMS {flag} must be false")
        if str(st.get("underlying", "")).upper() != cfg.underlying.upper():
            raise RmsValidationError(f"{label} RMS underlying mismatch: {st.get('underlying')!r}")
        if not native and str(st.get("exchange", "")).upper() != cfg.exchange.upper():
            raise RmsValidationError(f"{label} RMS exchange mismatch: {st.get('exchange')!r}")
        if str(st.get("product", "")).upper() != "MIS":
            raise RmsValidationError(f"{label} RMS product must be MIS, got {st.get('product')!r}")
        if str(st.get("exit_time", "")).strip() != str(cfg.exit_at):
            raise RmsValidationError(f"{label} RMS exit_time mismatch: {st.get('exit_time')!r} != {cfg.exit_at!r}")

        overall = _check_finite_num(st.get("overall_sl_mtm"), f"{label} RMS overall_sl_mtm")
        if abs(overall - expected_mtm) > 1e-6:
            raise RmsValidationError(f"{label} RMS overall_sl_mtm mismatch: {overall!r} != {expected_mtm}")

        legs = st.get("legs")
        if not isinstance(legs, list) or len(legs) != 1 or not isinstance(legs[0], dict):
            raise RmsValidationError(f"{label} RMS must have exactly 1 BUY leg")
        leg = legs[0]
        if str(leg.get("action", leg.get("position", ""))).upper() not in ("B", "BUY"):
            raise RmsValidationError(f"{label} RMS leg action must be BUY, got {leg.get('action')!r}")
        if str(leg.get("option_type", "")).upper() != expected_side:
            raise RmsValidationError(
                f"{label} RMS leg option_type swapped or wrong: expected {expected_side}, got {leg.get('option_type')!r}"
            )
        if not native and str(leg.get("expiry_policy", "")).strip().lower() not in _ALLOWED_EXPIRY_POLICIES:
            raise RmsValidationError(f"{label} RMS unsupported expiry_policy: {leg.get('expiry_policy')!r}")
        if str(leg.get("offset", leg.get("atm_offset", ""))).strip().upper() != expected_offset:
            raise RmsValidationError(
                f"{label} RMS offset mismatch: expected {expected_offset}, got {leg.get('offset')!r}"
            )
        if int(leg.get("lots", 0)) != 1:
            raise RmsValidationError(f"{label} RMS leg lots must be 1, got {leg.get('lots')!r}")
        if leg.get("risk_unit", "points" if native else "percent") != "percent":
            raise RmsValidationError(f"{label} RMS leg requires percentage exits")
        leg_sl = _check_finite_num(leg.get("sl_pct", leg.get("sl_pts")), f"{label} RMS sl_pct")
        leg_tgt = _check_finite_num(leg.get("target_pct", leg.get("target_pts")), f"{label} RMS target_pct")
        if abs(leg_sl - expected_sl) > 1e-6:
            raise RmsValidationError(f"{label} RMS sl_pct mismatch: {leg_sl!r} != {expected_sl}")
        if abs(leg_tgt - expected_tgt) > 1e-6:
            raise RmsValidationError(f"{label} RMS target_pct mismatch: {leg_tgt!r} != {expected_tgt}")

        if require_idle:
            run_state = str(st.get("status", "")).strip().lower()
            if run_state not in _IDLE_STATUSES or st.get("active_run_id") is not None:
                raise RmsValidationError(
                    f"{label} RMS strategy is not idle (status={run_state!r}, active_run_id={st.get('active_run_id')!r})"
                )

    return {
        "ce_rms_id": int(ce_rms_id),
        "pe_rms_id": int(pe_rms_id),
        "underlying": cfg.underlying.upper(),
        "product": "MIS",
        "exit_time": cfg.exit_at,
        "expected_sl_pct": expected_sl,
        "expected_target_pct": expected_tgt,
        "expected_overall_sl_mtm": expected_mtm,
        "offset": expected_offset,
    }


def classify_order(order: dict[str, Any]) -> Literal["PENDING", "PARTIAL", "FILLED", "REJECTED", "CANCELLED", "UNKNOWN"]:
    """Classify an RMS order using BOTH status and filled quantity."""
    if not isinstance(order, dict):
        return "UNKNOWN"
    status = str(order.get("status", "")).strip().upper()
    try:
        qty = int(order.get("quantity", 0))
        filled = int(order.get("filled_quantity", 0))
    except (TypeError, ValueError):
        return "UNKNOWN"
    if qty <= 0 or filled < 0 or filled > qty:
        return "UNKNOWN"
    if filled == qty:
        return "FILLED"
    if filled > 0:
        return "PARTIAL"
    if status == "REJECTED":
        return "REJECTED"
    if status in ("CANCELLED", "CANCELED"):
        return "CANCELLED"
    if status in _PENDING_STATUSES:
        return "PENDING"
    return "UNKNOWN"


class RmsClient:
    """Bounded HTTP client for OpenAlgo Strategy RMS endpoints (sandbox-only mutations)."""

    def __init__(
        self,
        *,
        host: str,
        api_key: str,
        timeout_seconds: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.host = str(host).rstrip("/")
        self._api_key = str(api_key)
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = dict(body)
        payload["apikey"] = self._api_key
        try:
            with httpx.Client(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=self.timeout_seconds,
            ) as client:
                resp = client.post(f"{self.host}{path}", json=payload)
        except httpx.HTTPError as exc:
            raise RmsError(f"RMS transport error ({type(exc).__name__}) on {path}") from None
        if resp.status_code >= 400:
            raise RmsError(f"RMS HTTP {resp.status_code} on {path}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RmsValidationError(f"Malformed JSON from RMS on {path}") from exc
        if isinstance(data, dict) and data.get("status") == "success" and "data" not in data:
            # The Strategy API returns start fields at the top level.
            if path == "/api/v1/strategy/start" and "run_id" in data:
                return {"data": data}
        if not isinstance(data, dict) or data.get("status") != "success" or "data" not in data:
            raise RmsValidationError(f"RMS response missing required fields on {path}")
        return data

    def status(self, strategy_id: int) -> dict[str, Any]:
        reply = self._post("/api/v1/strategy/status", {"strategy_id": int(strategy_id)})
        if not isinstance(reply["data"], dict):
            raise RmsValidationError("RMS status data must be an object")
        row = reply["data"]
        if "current_run_id" in row:
            return {**row, "active_run_id": row["current_run_id"]}
        return row

    def runs(self, strategy_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
        reply = self._post("/api/v1/strategy/runs", {"strategy_id": int(strategy_id), "limit": int(limit)})
        data = reply["data"]
        if isinstance(data, dict):
            if data.get("has_more") or data.get("truncated"):
                raise RmsValidationError("RMS runs history truncated")
            items = data.get("runs")
        else:
            items = data
        if not isinstance(items, list) or not all(isinstance(r, dict) for r in items):
            raise RmsValidationError("RMS runs response must contain a list of run objects")
        if len(items) >= int(limit):
            raise RmsValidationError("RMS runs history hit limit (possibly truncated)")
        return items

    def orders(self, strategy_id: int, run_id: int, *, limit: int = 500) -> list[dict[str, Any]]:
        reply = self._post(
            "/api/v1/strategy/orders",
            {"strategy_id": int(strategy_id), "run_id": int(run_id)},
        )
        data = reply["data"]
        items = data.get("orders") if isinstance(data, dict) else data
        if isinstance(data, dict) and (data.get("has_more") or data.get("truncated")):
            raise RmsValidationError("RMS orders history truncated")
        if not isinstance(items, list) or not all(isinstance(r, dict) for r in items):
            raise RmsValidationError("RMS orders response must contain a list of order objects")
        if len(items) >= int(limit):
            raise RmsValidationError("RMS orders history hit limit (possibly truncated)")
        return items

    def start(self, strategy_id: int, mode: str = "sandbox") -> dict[str, Any]:
        if str(mode).strip().lower() != "sandbox":
            raise RmsOwnershipError(f"Refusing non-sandbox RMS start: mode={mode!r}")
        reply = self._post(
            "/api/v1/strategy/start",
            {"strategy_id": int(strategy_id), "mode": "sandbox"},
        )
        if not isinstance(reply["data"], dict):
            raise RmsValidationError("RMS start data must be an object")
        return reply["data"]


__all__ = [
    "RmsClient",
    "RmsError",
    "RmsOwnershipError",
    "RmsValidationError",
    "classify_order",
    "filter_runs_by_ist_date",
    "validate_pair_config",
]
