"""Sole OpenAlgo API and Strategy RMS HTTP/WS gateway for PRISM Option 2.

Read-only mode checks only: never toggles server execution mode.
Plain ASCII logging only.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Literal

import httpx
from openalgo import api as openalgo_api

from prism.credentials import OpenAlgoCreds
from prism.live.isolation import IsolationReport

logger = logging.getLogger(__name__)

SIGNAL_ACTIONS = frozenset({"long_entry", "long_exit", "short_entry", "short_exit"})
BATCH_ACTIONS = frozenset({"start", "stop"})


class SandboxBlockedError(RuntimeError):
    """Raised when isolation fails, server mode is not analyze/sandbox, or status check times out."""


def spot_feed_client(api_key: str, host: str, ws_url: str | None):
    """Create the SDK client used for spot history and LTP only."""
    return openalgo_api(api_key=api_key, host=host, ws_url=ws_url, auto_reconnect=False)


def normalize_ws_tick(msg: dict) -> dict:
    """Normalize OpenAlgo WebSocket LTP ticks (ISO-8601 UTC strings or int epoch timestamps)."""
    inner = msg.get("data") if isinstance(msg.get("data"), dict) else msg
    symbol = inner.get("symbol") or msg.get("symbol")
    exchange = inner.get("exchange") or msg.get("exchange")
    ltp_raw = inner.get("ltp") if inner.get("ltp") is not None else msg.get("ltp")
    ts_raw = inner.get("timestamp") if inner.get("timestamp") is not None else msg.get("timestamp")
    if symbol is None or ltp_raw is None or ts_raw is None:
        raise ValueError("WebSocket tick missing required symbol, ltp, or timestamp field")

    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
        ts_epoch = float(ts_raw)
        if ts_epoch > 1e11:
            # Normalize epoch milliseconds once at the feed boundary.
            ts_epoch /= 1000.0
    elif isinstance(ts_raw, str):
        parsed = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        ts_epoch = parsed.timestamp()
    else:
        raise ValueError(f"Unsupported tick timestamp type: {type(ts_raw).__name__}")

    return {
        "symbol": str(symbol),
        "exchange": str(exchange) if exchange is not None else "",
        "ltp": float(ltp_raw),
        "ts": ts_epoch,
    }


def _assert_fno_safe(exchange: str | None, product: str | None) -> None:
    if product and product.upper() == "CNC" and (exchange or "NFO").upper() in {"NFO", "BFO", "MCX", "CDS"}:
        raise ValueError("CNC product is forbidden on F&O contracts; use NRML or MIS.")


class OpenAlgoGateway:
    """Single loopback gateway wrapping OpenAlgo Strategy RMS and read-only SDK helpers."""

    def __init__(
        self,
        creds: OpenAlgoCreds,
        isolation: IsolationReport,
        expected_mode: Literal["sandbox"] = "sandbox",
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if expected_mode != "sandbox":
            raise SandboxBlockedError(f"Option 2 qualification only permits sandbox mode, got {expected_mode!r}")
        self.creds = creds
        self.isolation = isolation
        self.expected_mode = expected_mode
        self.timeout = float(timeout)
        self._transport = transport
        self._sdk_client = None

    def _http_post(
        self,
        path: str,
        body: dict,
        *,
        include_apikey: bool = True,
        redacted_path: str | None = None,
    ) -> dict:
        display_path = redacted_path or path
        payload = dict(body)
        if include_apikey:
            payload["apikey"] = self.creds.api_key
        url = f"{self.creds.host}{path}"
        try:
            with httpx.Client(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=self.timeout,
            ) as client:
                resp = client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAlgo transport error ({type(exc).__name__}) on {display_path}") from None
        if resp.status_code >= 400:
            raise RuntimeError(f"OpenAlgo HTTP {resp.status_code} on {display_path}")
        return resp.json()

    def sdk_client(self):
        """Lazily build the official OpenAlgo SDK client (isolated to this module)."""
        if self._sdk_client is None:
            self._sdk_client = openalgo_api(
                api_key=self.creds.api_key,
                host=self.creds.host,
                ws_url=self.creds.ws_url,
            )
        return self._sdk_client

    def require_mode(self) -> dict:
        """Read-only isolation + server mode check; fails closed on any discrepancy or timeout."""
        if not self.isolation.isolated:
            raise SandboxBlockedError(
                f"Static isolation check failed: {'; '.join(self.isolation.failures)}"
            )
        try:
            reply = self._http_post("/api/v1/analyzer", {})
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            raise SandboxBlockedError(f"Analyzer status check failed: {type(exc).__name__}") from exc

        data = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(data, dict):
            raise SandboxBlockedError("Analyzer status response missing data object.")

        analyze_mode = data.get("analyze_mode")
        mode = data.get("mode")
        if analyze_mode is not True or mode != "analyze":
            raise SandboxBlockedError(
                f"Server is NOT in analyzer/sandbox mode (analyze_mode={analyze_mode!r}, mode={mode!r})."
            )
        return data

    # --- Strategy RMS REST surface (/api/v1/strategy/*) ---

    def list_strategies(self, *, status: str | None = None, q: str | None = None) -> dict:
        body: dict = {}
        if status is not None:
            body["status"] = status
        if q is not None:
            body["q"] = q
        return self._http_post("/api/v1/strategy/list", body)

    def strategy_status(self, strategy_id: int) -> dict:
        return self._http_post("/api/v1/strategy/status", {"strategy_id": int(strategy_id)})

    def strategy_start(self, strategy_id: int, *, mode: Literal["sandbox"] = "sandbox") -> dict:
        if mode != "sandbox":
            raise SandboxBlockedError(f"Refusing non-sandbox strategy start: mode={mode!r}")
        self.require_mode()
        return self._http_post(
            "/api/v1/strategy/start",
            {"strategy_id": int(strategy_id), "mode": "sandbox"},
        )

    def strategy_stop(self, strategy_id: int) -> dict:
        self.require_mode()
        return self._http_post("/api/v1/strategy/stop", {"strategy_id": int(strategy_id)})

    def strategy_close_all(self, strategy_id: int) -> dict:
        self.require_mode()
        return self._http_post("/api/v1/strategy/close_all", {"strategy_id": int(strategy_id)})

    def strategy_close_leg(self, strategy_id: int, leg_id: int) -> dict:
        self.require_mode()
        return self._http_post(
            "/api/v1/strategy/close_leg",
            {"strategy_id": int(strategy_id), "leg_id": int(leg_id)},
        )

    def strategy_runs(self, strategy_id: int, *, limit: int = 100) -> dict:
        return self._http_post("/api/v1/strategy/runs", {"strategy_id": int(strategy_id), "limit": int(limit)})

    def strategy_orders(self, strategy_id: int, *, run_id: int | None = None) -> dict:
        body: dict = {"strategy_id": int(strategy_id)}
        if run_id is not None:
            body["run_id"] = int(run_id)
        return self._http_post("/api/v1/strategy/orders", body)

    def strategy_events(self, strategy_id: int, *, run_id: int | None = None, limit: int = 500) -> dict:
        body: dict = {"strategy_id": int(strategy_id), "limit": int(limit)}
        if run_id is not None:
            body["run_id"] = int(run_id)
        return self._http_post("/api/v1/strategy/events", body)

    def send_webhook_signal(
        self,
        webhook_token: str,
        action: str,
        payload: dict,
    ) -> dict:
        if action not in SIGNAL_ACTIONS and action not in BATCH_ACTIONS:
            raise ValueError(f"Unsupported webhook action: {action!r}")
        _assert_fno_safe(payload.get("exchange"), payload.get("product"))
        self.require_mode()
        body = dict(payload)
        body["action"] = action
        if action == "start":
            body["mode"] = "sandbox"
        logger.info("Sending Strategy RMS webhook action=%s", action)
        return self._http_post(
            f"/strategy/webhook/{webhook_token}",
            body,
            include_apikey=False,
            redacted_path="/strategy/webhook/<redacted>",
        )

    # --- Direct sandbox-only order & book REST surface (no closeposition/cancelallorder) ---

    def _post_allow_status(self, path: str, body: dict) -> tuple[int, dict]:
        payload = dict(body)
        payload["apikey"] = self.creds.api_key
        url = f"{self.creds.host}{path}"
        try:
            with httpx.Client(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=self.timeout,
            ) as client:
                resp = client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAlgo transport error ({type(exc).__name__}) on {path}") from None
        try:
            parsed = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"OpenAlgo non-JSON HTTP {resp.status_code} on {path}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"OpenAlgo invalid JSON envelope on {path}")
        return resp.status_code, parsed

    def place_order(
        self,
        *,
        strategy: str,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        pricetype: str,
        product: str,
        price: float = 0.0,
        trigger_price: float = 0.0,
        disclosed_quantity: int = 0,
    ) -> tuple[int, dict]:
        _assert_fno_safe(exchange, product)
        if pricetype not in ("MARKET", "LIMIT", "SL", "SL-M"):
            raise ValueError(f"Unsupported pricetype: {pricetype!r}")
        self.require_mode()
        return self._post_allow_status(
            "/api/v1/placeorder",
            {
                "strategy": str(strategy),
                "exchange": str(exchange).upper(),
                "symbol": str(symbol).upper(),
                "action": str(action).upper(),
                "quantity": int(quantity),
                "pricetype": str(pricetype),
                "product": str(product).upper(),
                "price": float(price),
                "trigger_price": float(trigger_price),
                "disclosed_quantity": int(disclosed_quantity),
            },
        )

    def modify_order(
        self,
        *,
        order_id: str,
        strategy: str,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        pricetype: str,
        product: str,
        price: float,
        trigger_price: float = 0.0,
        disclosed_quantity: int = 0,
    ) -> tuple[int, dict]:
        _assert_fno_safe(exchange, product)
        if pricetype not in ("MARKET", "LIMIT", "SL", "SL-M"):
            raise ValueError(f"Unsupported pricetype: {pricetype!r}")
        self.require_mode()
        return self._post_allow_status(
            "/api/v1/modifyorder",
            {
                "orderid": str(order_id),
                "strategy": str(strategy),
                "exchange": str(exchange).upper(),
                "symbol": str(symbol).upper(),
                "action": str(action).upper(),
                "quantity": int(quantity),
                "pricetype": str(pricetype),
                "product": str(product).upper(),
                "price": float(price),
                "trigger_price": float(trigger_price),
                "disclosed_quantity": int(disclosed_quantity),
            },
        )

    def cancel_order(self, *, order_id: str, strategy: str) -> tuple[int, dict]:
        self.require_mode()
        return self._post_allow_status(
            "/api/v1/cancelorder",
            {"orderid": str(order_id), "strategy": str(strategy)},
        )

    def order_status(self, *, order_id: str, strategy: str) -> dict:
        return self._http_post(
            "/api/v1/orderstatus",
            {"orderid": str(order_id), "strategy": str(strategy)},
        )

    def orderbook(self) -> dict:
        return self._http_post("/api/v1/orderbook", {})

    def tradebook(self) -> dict:
        return self._http_post("/api/v1/tradebook", {})

    def positionbook(self) -> dict:
        return self._http_post("/api/v1/positionbook", {})

    def funds(self) -> dict:
        return self._http_post("/api/v1/funds", {})

    # --- Read-only market/reference helpers via official SDK ---

    def symbol_info(self, symbol: str, exchange: str = "NFO") -> dict:
        return self.sdk_client().symbol(symbol=symbol, exchange=exchange)

    def optionsymbol(self, underlying: str, exchange: str, expiry_date: str, offset: str, option_type: str) -> dict:
        return self.sdk_client().optionsymbol(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            offset=offset,
            option_type=option_type,
        )

    def expiries(self, symbol: str, exchange: str = "NFO", instrumenttype: str = "options") -> dict:
        return self.sdk_client().expiry(symbol=symbol, exchange=exchange, instrumenttype=instrumenttype)

    def holidays(self, year: int) -> dict:
        return self.sdk_client().holidays(year=int(year))

    def timings(self, date: str) -> dict:
        return self.sdk_client().timings(date=date)

    def connect_ws_ltp(self):
        return self.sdk_client().connect()
