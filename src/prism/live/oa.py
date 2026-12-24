"""Analyzer-mode-only OpenAlgo order gateway for standalone strategy exports.

Read-only mode checks only: never toggles server execution mode.
"""

from __future__ import annotations

from typing import Literal

import httpx


class SandboxBlockedError(RuntimeError):
    """Raised when server mode is not Analyze or the status check fails."""


def _assert_fno_safe(exchange: str | None, product: str | None) -> None:
    if product and product.upper() == "CNC" and (exchange or "NFO").upper() in {"NFO", "BFO", "MCX", "CDS"}:
        raise ValueError("CNC product is forbidden on F&O contracts; use NRML or MIS.")


class OpenAlgoGateway:
    """Direct order and reconciliation API guarded by the current Analyzer mode."""

    def __init__(
        self,
        host: str,
        api_key: str,
        expected_mode: Literal["sandbox"] = "sandbox",
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if expected_mode != "sandbox":
            raise SandboxBlockedError(f"Option 2 qualification only permits sandbox mode, got {expected_mode!r}")
        self.host = host.rstrip("/")
        self.api_key = api_key
        self.expected_mode = expected_mode
        self.timeout = float(timeout)
        self._transport = transport

    def _http_post(self, path: str, body: dict) -> dict:
        payload = dict(body)
        payload["apikey"] = self.api_key
        url = f"{self.host}{path}"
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
        if resp.status_code >= 400:
            raise RuntimeError(f"OpenAlgo HTTP {resp.status_code} on {path}")
        return resp.json()

    def require_mode(self) -> dict:
        """Fail closed unless OpenAlgo confirms Analyze mode."""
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

    # --- Direct sandbox-only order and reconciliation API ---

    def _post_allow_status(self, path: str, body: dict) -> tuple[int, dict]:
        payload = dict(body)
        payload["apikey"] = self.api_key
        url = f"{self.host}{path}"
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
