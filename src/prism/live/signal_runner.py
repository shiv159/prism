"""Thin Option 2 live Spot-signal dispatcher delegating OMS/SL/RMS to OpenAlgo Server."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Literal

from prism.core.strike import resolve_option_strike
from prism.live.oa import BATCH_ACTIONS, OpenAlgoGateway, SIGNAL_ACTIONS, SandboxBlockedError

logger = logging.getLogger(__name__)


def _validate_lot_multiple(quantity: int, lot_size: int) -> None:
    if lot_size <= 0 or quantity <= 0 or quantity % lot_size != 0:
        raise ValueError(f"Quantity {quantity} must be a positive multiple of lot size {lot_size}.")


class SignalDispatcher:
    """Evaluates/validates Spot-signal intents and forwards them to Strategy RMS."""

    def __init__(
        self,
        gateway: OpenAlgoGateway,
        strategy_id: int,
        *,
        webhook_token: str | None = None,
        lot_size: int = 65,
        decision_log: Path | None = None,
    ) -> None:
        self.gateway = gateway
        self.strategy_id = int(strategy_id)
        self.webhook_token = webhook_token or gateway.creds.webhook_token
        self.lot_size = int(lot_size)
        self.decision_log = Path(decision_log) if decision_log is not None else None
        self._lock = threading.Lock()
        self._sent_keys: set[tuple[int, int, str]] = set()
        self._ambiguous_keys: set[tuple[int, int, str]] = set()

    def _log_decision(self, record: dict) -> None:
        if self.decision_log is None:
            return
        self.decision_log.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts_utc": datetime.now(timezone.utc).isoformat(), **record}
        with self.decision_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def dispatch_signal(
        self,
        *,
        action: str,
        bar_close_ts: int,
        decision_close: float,
        step: int,
        side: Literal["CE", "PE"],
        offset: int,
        quantity: int,
        leg_id: int | str | None = None,
        symbol: str | None = None,
        exchange: str = "NFO",
        product: str = "NRML",
    ) -> dict:
        """Validate mode, lot size, product, kind, leg/symbol, and dedupe before dispatch."""
        if product.upper() == "CNC" and exchange.upper() in {"NFO", "BFO", "MCX", "CDS"}:
            raise ValueError("CNC product is forbidden on F&O contracts.")
        _validate_lot_multiple(int(quantity), self.lot_size)

        if action in SIGNAL_ACTIONS and leg_id is None and not (symbol and str(symbol).strip()):
            raise ValueError("Signal webhook requires leg_id or symbol to match a configured strategy leg.")

        dedupe_key = (self.strategy_id, int(bar_close_ts), action)
        with self._lock:
            if dedupe_key in self._sent_keys or dedupe_key in self._ambiguous_keys:
                result = {
                    "status": "duplicate_ignored",
                    "strategy_id": self.strategy_id,
                    "bar_close_ts": int(bar_close_ts),
                    "action": action,
                    "reason": "ambiguous_inflight" if dedupe_key in self._ambiguous_keys else "already_sent",
                }
                self._log_decision(result)
                return result

        # Mandatory read-only sandbox/analyzer check immediately before any dispatch.
        self.gateway.require_mode()

        # Exact OpenAlgo 2.0.4.3 /api/v1/strategy/status envelope: {"status":"success","data":{...},"run":...}
        status_reply = self.gateway.strategy_status(self.strategy_id)
        strat = (status_reply.get("data") if isinstance(status_reply, dict) else None) or {}
        if strat.get("live_enabled") is True and self.gateway.expected_mode == "sandbox":
            raise SandboxBlockedError(
                f"Refusing sandbox dispatch: strategy_id={self.strategy_id} has live_enabled=True."
            )

        kind = str(strat.get("strategy_kind", "")).lower()
        if kind not in {"signal", "batch"}:
            refusal = {
                "status": "refused",
                "reason": f"Unknown or missing strategy_kind ({kind!r}); failing closed.",
                "strategy_id": self.strategy_id,
                "action": action,
            }
            self._log_decision(refusal)
            return refusal
        if kind == "batch" and action in SIGNAL_ACTIONS:
            refusal = {
                "status": "refused",
                "reason": "Action mismatch: cannot send signal action to a batch strategy kind.",
                "strategy_id": self.strategy_id,
                "action": action,
            }
            self._log_decision(refusal)
            return refusal
        if kind == "signal" and action in BATCH_ACTIONS:
            refusal = {
                "status": "refused",
                "reason": "Action mismatch: cannot send batch action to a signal strategy kind.",
                "strategy_id": self.strategy_id,
                "action": action,
            }
            self._log_decision(refusal)
            return refusal

        if not self.webhook_token:
            raise ValueError("webhook_token is required to dispatch Strategy RMS webhook signals.")

        # Resolve strike strictly from decision_bar.close (never arrival LTP).
        strike = resolve_option_strike(decision_close, step, side, offset)
        payload: dict = {
            "bar_close_ts": int(bar_close_ts),
            "decision_close": float(decision_close),
            "side": side.upper(),
            "strike": strike,
            "offset": int(offset),
            "quantity": int(quantity),
            "exchange": exchange.upper(),
            "product": product.upper(),
        }
        if leg_id is not None:
            payload["leg_id"] = leg_id
        if symbol is not None:
            payload["symbol"] = str(symbol)

        # Mark ambiguous BEFORE sending so transport timeouts/5xx block blind retries.
        with self._lock:
            self._ambiguous_keys.add(dedupe_key)
        try:
            response = self.gateway.send_webhook_signal(self.webhook_token, action, payload)
        except Exception:
            self._log_decision(
                {
                    "status": "ambiguous",
                    "strategy_id": self.strategy_id,
                    "bar_close_ts": int(bar_close_ts),
                    "action": action,
                }
            )
            raise

        with self._lock:
            self._ambiguous_keys.discard(dedupe_key)
            self._sent_keys.add(dedupe_key)

        outcome = {
            "status": "sent",
            "strategy_id": self.strategy_id,
            "bar_close_ts": int(bar_close_ts),
            "action": action,
            "strike": strike,
            "side": side.upper(),
            "response_status": response.get("status") if isinstance(response, dict) else None,
        }
        self._log_decision(outcome)
        logger.info("Dispatched action=%s strategy_id=%d strike=%d side=%s", action, self.strategy_id, strike, side.upper())
        return outcome
