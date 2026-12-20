"""Option 2A live dispatcher for OpenAlgo 2.0.4.3 batch index-option strategies.

OpenAlgo 2.0.4.3 disables index options in ``signal`` mode; ``batch`` strategies
support NIFTY/SENSEX/BANKNIFTY ATM-relative options, per-leg SL/target/trailing,
overall MTM caps, daily loss limits, and scheduled square-off via
``/api/v1/strategy/{start,stop,close_all}`` with no webhook token required.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Literal

from prism.live.oa import OpenAlgoGateway, SandboxBlockedError

logger = logging.getLogger(__name__)

RouteKey = tuple[str, str, int]


class BatchDispatcher:
    """Routes Spot option intents to preconfigured OpenAlgo ``batch`` strategies."""

    def __init__(
        self,
        gateway: OpenAlgoGateway,
        routes: dict[RouteKey, int],
        *,
        decision_log: Path | None = None,
    ) -> None:
        self.gateway = gateway
        self.routes = {
            (u.upper(), s.upper(), int(o)): int(sid)
            for (u, s, o), sid in routes.items()
        }
        self.decision_log = Path(decision_log) if decision_log is not None else None
        self._lock = threading.Lock()
        self._sent_keys: set[tuple[int, int, str]] = set()
        self._ambiguous_keys: set[tuple[int, int, str]] = set()

    def _resolve_strategy_id(self, underlying: str, side: str, offset: int) -> int:
        key = (underlying.upper(), side.upper(), int(offset))
        if key not in self.routes:
            raise KeyError(f"No OpenAlgo batch strategy configured for route {key}.")
        return self.routes[key]

    def _log_decision(self, record: dict) -> None:
        if self.decision_log is None:
            return
        self.decision_log.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts_utc": datetime.now(timezone.utc).isoformat(), **record}
        with self.decision_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def enter(
        self,
        *,
        underlying: str,
        side: Literal["CE", "PE"],
        offset: int,
        bar_close_ts: int,
    ) -> dict:
        """Start the matching sandbox ``batch`` strategy after fail-closed checks."""
        sid = self._resolve_strategy_id(underlying, side, offset)
        dedupe_key = (sid, int(bar_close_ts), "start")
        with self._lock:
            if dedupe_key in self._sent_keys or dedupe_key in self._ambiguous_keys:
                outcome = {
                    "status": "duplicate_ignored",
                    "strategy_id": sid,
                    "bar_close_ts": int(bar_close_ts),
                    "reason": "ambiguous_inflight" if dedupe_key in self._ambiguous_keys else "already_sent",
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
                "strategy_id": sid,
                "reason": f"Expected strategy_kind='batch' for Option 2A, got {kind!r}.",
            }
            self._log_decision(refusal)
            return refusal
        if str(strat.get("status", "")).lower() == "running":
            already = {
                "status": "already_running",
                "strategy_id": sid,
                "bar_close_ts": int(bar_close_ts),
            }
            self._log_decision(already)
            return already

        with self._lock:
            self._ambiguous_keys.add(dedupe_key)
        try:
            reply = self.gateway.strategy_start(sid, mode="sandbox")
        except Exception:
            self._log_decision({"status": "ambiguous", "strategy_id": sid, "bar_close_ts": int(bar_close_ts)})
            raise

        with self._lock:
            self._ambiguous_keys.discard(dedupe_key)
            self._sent_keys.add(dedupe_key)

        outcome = {
            "status": "started",
            "strategy_id": sid,
            "mode": "sandbox",
            "bar_close_ts": int(bar_close_ts),
            "run_id": reply.get("run_id") if isinstance(reply, dict) else None,
            "legs": reply.get("legs") if isinstance(reply, dict) else None,
        }
        self._log_decision(outcome)
        logger.info("Started batch strategy_id=%d mode=sandbox", sid)
        return outcome

    def exit(
        self,
        *,
        underlying: str,
        side: Literal["CE", "PE"],
        offset: int,
    ) -> dict:
        """Close all open legs for the matching sandbox ``batch`` strategy."""
        sid = self._resolve_strategy_id(underlying, side, offset)
        self.gateway.require_mode()

        status_reply = self.gateway.strategy_status(sid)
        strat = (status_reply.get("data") if isinstance(status_reply, dict) else None) or {}
        if strat.get("live_enabled") is True and self.gateway.expected_mode == "sandbox":
            raise SandboxBlockedError(
                f"Refusing sandbox exit: strategy_id={sid} has live_enabled=True."
            )
        if str(strat.get("status", "")).lower() != "running" and strat.get("current_run_id") is None:
            outcome = {"status": "already_stopped", "strategy_id": sid}
            self._log_decision(outcome)
            return outcome

        reply = self.gateway.strategy_close_all(sid)
        outcome = {
            "status": "closed",
            "strategy_id": sid,
            "run_id": reply.get("run_id") if isinstance(reply, dict) else None,
            "stop_pending": reply.get("stop_pending") if isinstance(reply, dict) else None,
        }
        self._log_decision(outcome)
        logger.info("Closed batch strategy_id=%d", sid)
        return outcome
