"""Legacy batch dispatcher addressing findings #4 and #5 in docs/superpowers/plans/2026-12-21-option-b-lite.md.

Each PRISM strategy owns a unique OpenAlgo ``batch`` Strategy RMS ID (no sharing).
Intents are atomically persisted under FileLock BEFORE submission so restarts,
timeouts, and ``stop_pending=True`` responses fail closed pending reconciliation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading
from typing import Literal

from prism.live.oa import OpenAlgoGateway, SandboxBlockedError
from prism.lock import FileLock

logger = logging.getLogger(__name__)

RouteKey = tuple[str, str, int]


@dataclass(frozen=True)
class StrategyBinding:
    prism_strategy_id: str
    rms_strategy_id: int
    underlying: str
    side: Literal["CE", "PE"]
    offset: int
    expiry: str
    quantity: int
    resolution_mode: Literal["exact", "atm_relative"] = "atm_relative"


class BatchDispatcher:
    """Routes Spot option intents to independently owned OpenAlgo ``batch`` strategies."""

    def __init__(
        self,
        gateway: OpenAlgoGateway,
        routes: dict[RouteKey, int] | None = None,
        *,
        bindings: list[StrategyBinding] | None = None,
        decision_log: Path | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.gateway = gateway
        self.decision_log = Path(decision_log) if decision_log is not None else None
        self.state_path = Path(state_path) if state_path is not None else None
        self._lock = threading.Lock()

        self._bindings: dict[str, StrategyBinding] = {}
        self.routes: dict[RouteKey, int] = {}
        seen_rms_ids: set[int] = set()

        if bindings is not None:
            for b in bindings:
                if b.prism_strategy_id in self._bindings:
                    raise ValueError(f"Duplicate prism_strategy_id: {b.prism_strategy_id}")
                if b.rms_strategy_id in seen_rms_ids:
                    raise ValueError(
                        f"Shared rms_strategy_id={b.rms_strategy_id} forbidden; "
                        "each PRISM strategy must own an independent OpenAlgo RMS strategy."
                    )
                seen_rms_ids.add(b.rms_strategy_id)
                self._bindings[b.prism_strategy_id] = b
                route_key = (b.underlying.upper(), b.side.upper(), int(b.offset))
                self.routes.setdefault(route_key, int(b.rms_strategy_id))
        elif routes is not None:
            for (u, s, o), sid in routes.items():
                sid_i = int(sid)
                if sid_i in seen_rms_ids:
                    raise ValueError(
                        f"Shared rms_strategy_id={sid_i} forbidden across distinct routes."
                    )
                seen_rms_ids.add(sid_i)
                rk = (u.upper(), s.upper(), int(o))
                self.routes[rk] = sid_i
                pid = f"{rk[0]}_{rk[1]}_{rk[2]}"
                self._bindings[pid] = StrategyBinding(
                    prism_strategy_id=pid,
                    rms_strategy_id=sid_i,
                    underlying=rk[0],
                    side=rk[1],  # type: ignore[arg-type]
                    offset=rk[2],
                    expiry="UNSPECIFIED",
                    quantity=0,
                )
        else:
            raise ValueError("Provide either bindings or routes.")

        self._state: dict[str, dict] = self._load_state()

    @classmethod
    def from_bindings(
        cls,
        gateway: OpenAlgoGateway,
        bindings: list[StrategyBinding],
        *,
        decision_log: Path | None = None,
        state_path: Path | None = None,
    ) -> "BatchDispatcher":
        return cls(gateway, bindings=bindings, decision_log=decision_log, state_path=state_path)

    def _state_lock_path(self) -> Path:
        assert self.state_path is not None
        return self.state_path.with_name(self.state_path.name + ".lock")

    def _load_state(self) -> dict[str, dict]:
        if self.state_path is None or not self.state_path.is_file():
            return {}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save_state_locked(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        payload = json.dumps(self._state, indent=2, sort_keys=True) + "\n"
        with FileLock(self._state_lock_path()):
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.state_path)

    def _log_decision(self, record: dict) -> None:
        if self.decision_log is None:
            return
        self.decision_log.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts_utc": datetime.now(timezone.utc).isoformat(), **record}
        with self.decision_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def _get_binding_by_route(self, underlying: str, side: str, offset: int) -> StrategyBinding:
        key = (underlying.upper(), side.upper(), int(offset))
        if key not in self.routes:
            raise KeyError(f"No OpenAlgo batch strategy configured for route {key}.")
        sid = self.routes[key]
        for b in self._bindings.values():
            if b.rms_strategy_id == sid:
                return b
        raise KeyError(f"Missing binding for strategy_id={sid}.")

    def enter_strategy(self, prism_strategy_id: str, *, bar_close_ts: int) -> dict:
        if prism_strategy_id not in self._bindings:
            raise KeyError(f"Unknown prism_strategy_id={prism_strategy_id!r}.")
        binding = self._bindings[prism_strategy_id]
        sid = binding.rms_strategy_id
        intent_key = f"{prism_strategy_id}:{int(bar_close_ts)}:start"

        # Atomic check + IN_FLIGHT reserve under lock, persisted before any HTTP send.
        with self._lock:
            existing = self._state.get(intent_key)
            if existing is not None:
                outcome = {
                    "status": "duplicate_ignored",
                    "prism_strategy_id": prism_strategy_id,
                    "strategy_id": sid,
                    "bar_close_ts": int(bar_close_ts),
                    "reason": existing.get("status", "already_recorded"),
                }
                self._log_decision(outcome)
                return outcome
            # Also block if this strategy has any unresolved STOP_PENDING / UNKNOWN intent.
            for rec in self._state.values():
                if rec.get("prism_strategy_id") == prism_strategy_id and rec.get("status") in ("IN_FLIGHT", "UNKNOWN", "STOP_PENDING"):
                    outcome = {
                        "status": "blocked_unresolved",
                        "prism_strategy_id": prism_strategy_id,
                        "strategy_id": sid,
                        "bar_close_ts": int(bar_close_ts),
                        "reason": f"prior_intent_{rec.get('status')}",
                    }
                    self._log_decision(outcome)
                    return outcome

        # Mandatory read-only sandbox/analyzer check immediately before any action.
        self.gateway.require_mode()

        status_reply = self.gateway.strategy_status(sid)
        strat = (status_reply.get("data") if isinstance(status_reply, dict) else None) or {}
        if strat.get("live_enabled") is True and self.gateway.expected_mode == "sandbox":
            raise SandboxBlockedError(
                f"Refusing sandbox start: strategy_id={sid} has live_enabled=True."
            )
        kind = str(strat.get("strategy_kind", "")).lower()
        if kind != "batch":
            refusal = {
                "status": "refused",
                "prism_strategy_id": prism_strategy_id,
                "strategy_id": sid,
                "reason": f"Expected strategy_kind='batch' for Option 2A, got {kind!r}.",
            }
            self._log_decision(refusal)
            return refusal
        if str(strat.get("status", "")).lower() == "running":
            already = {
                "status": "already_running",
                "prism_strategy_id": prism_strategy_id,
                "strategy_id": sid,
                "bar_close_ts": int(bar_close_ts),
                "current_run_id": strat.get("current_run_id"),
            }
            self._log_decision(already)
            return already

        with self._lock:
            self._state[intent_key] = {
                "prism_strategy_id": prism_strategy_id,
                "rms_strategy_id": sid,
                "bar_close_ts": int(bar_close_ts),
                "action": "start",
                "status": "IN_FLIGHT",
                "run_id": None,
                "resolution_mode": binding.resolution_mode,
            }
            self._save_state_locked()

        try:
            reply = self.gateway.strategy_start(sid, mode="sandbox")
        except Exception:
            with self._lock:
                self._state[intent_key]["status"] = "UNKNOWN"
                self._save_state_locked()
            self._log_decision(
                {"status": "unknown", "prism_strategy_id": prism_strategy_id, "strategy_id": sid, "bar_close_ts": int(bar_close_ts)}
            )
            raise

        run_id = reply.get("run_id") if isinstance(reply, dict) else None
        legs = reply.get("legs") if isinstance(reply, dict) else None
        with self._lock:
            self._state[intent_key].update(
                {
                    "status": "OPEN",
                    "run_id": run_id,
                    "legs": legs,
                }
            )
            self._save_state_locked()

        outcome = {
            "status": "started",
            "prism_strategy_id": prism_strategy_id,
            "strategy_id": sid,
            "mode": "sandbox",
            "bar_close_ts": int(bar_close_ts),
            "run_id": run_id,
            "legs": legs,
            "resolution_mode": binding.resolution_mode,
        }
        self._log_decision(outcome)
        logger.info("Started batch strategy_id=%d mode=sandbox run_id=%s", sid, run_id)
        return outcome

    def exit_strategy(self, prism_strategy_id: str, *, expected_run_id: int | None = None) -> dict:
        if prism_strategy_id not in self._bindings:
            raise KeyError(f"Unknown prism_strategy_id={prism_strategy_id!r}.")
        binding = self._bindings[prism_strategy_id]
        sid = binding.rms_strategy_id
        self.gateway.require_mode()

        status_reply = self.gateway.strategy_status(sid)
        strat = (status_reply.get("data") if isinstance(status_reply, dict) else None) or {}
        if strat.get("live_enabled") is True and self.gateway.expected_mode == "sandbox":
            raise SandboxBlockedError(
                f"Refusing sandbox exit: strategy_id={sid} has live_enabled=True."
            )

        current_run_id = strat.get("current_run_id")
        is_running = str(strat.get("status", "")).lower() == "running"
        if not is_running and current_run_id is None:
            outcome = {"status": "already_stopped", "prism_strategy_id": prism_strategy_id, "strategy_id": sid}
            self._log_decision(outcome)
            return outcome

        if expected_run_id is not None and current_run_id is not None and int(current_run_id) != int(expected_run_id):
            refusal = {
                "status": "refused",
                "prism_strategy_id": prism_strategy_id,
                "strategy_id": sid,
                "reason": f"Stale exit refused: expected run_id={expected_run_id}, active run_id={current_run_id}.",
            }
            self._log_decision(refusal)
            return refusal

        reply = self.gateway.strategy_close_all(sid)
        stop_pending = bool(reply.get("stop_pending")) if isinstance(reply, dict) else False
        new_status = "stop_pending" if stop_pending else "closed"

        with self._lock:
            for rec in self._state.values():
                if rec.get("prism_strategy_id") == prism_strategy_id and rec.get("status") in ("OPEN", "STOP_PENDING"):
                    rec["status"] = "STOP_PENDING" if stop_pending else "CLOSED"
            self._save_state_locked()

        outcome = {
            "status": new_status,
            "prism_strategy_id": prism_strategy_id,
            "strategy_id": sid,
            "run_id": reply.get("run_id") if isinstance(reply, dict) else current_run_id,
            "stop_pending": stop_pending,
        }
        self._log_decision(outcome)
        logger.info("Exit batch strategy_id=%d status=%s", sid, new_status)
        return outcome

    def enter(
        self,
        *,
        underlying: str,
        side: Literal["CE", "PE"],
        offset: int,
        bar_close_ts: int,
    ) -> dict:
        binding = self._get_binding_by_route(underlying, side, offset)
        return self.enter_strategy(binding.prism_strategy_id, bar_close_ts=bar_close_ts)

    def exit(
        self,
        *,
        underlying: str,
        side: Literal["CE", "PE"],
        offset: int,
        expected_run_id: int | None = None,
    ) -> dict:
        binding = self._get_binding_by_route(underlying, side, offset)
        return self.exit_strategy(binding.prism_strategy_id, expected_run_id=expected_run_id)
