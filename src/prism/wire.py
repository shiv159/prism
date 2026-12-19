"""Loopback-only OpenAlgo protocol rehearsal. All server responses are synthetic."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time

import httpx
from openalgo import api
from websocket._url import get_proxy_info
from websockets.sync.server import serve
from websockets.exceptions import ConnectionClosed

from .paper import Fixture
from . import streamtrade, dhan
import logging

LOCAL = "127.0.0.1"
PRICES = {"NIFTY": 22000, "BANKNIFTY": 48000, "INDIAVIX": 15}
SYMBOLS = [dict(exchange="NSE_INDEX", symbol=s) for s in PRICES]


def validate_server():
    """Send actual SDK HTTP requests to a short-lived, isolated fixture."""
    token = secrets.token_hex(16)
    with TemporaryDirectory() as tmp:
        fixture = Fixture(Path(tmp) / "orders.json", "none")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.connection.settimeout(2)
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length < 2048:
                    return self.send_error(400)
                body = json.loads(self.rfile.read(length))
                if body.get("apikey") != token:
                    return self.send_error(403)
                endpoint = self.path.removeprefix("/api/v1/")
                if endpoint == "analyzer":
                    result = fixture._make_request(endpoint, body)
                elif (
                    endpoint in ("strategy/start", "strategy/stop", "strategy/orders")
                    and body.get("strategy_id") == 1
                ):
                    if endpoint == "strategy/start" and body.get("mode") != "sandbox":
                        return self.send_error(403)
                    buy = endpoint == "strategy/start"
                    fixture.event = dict(
                        run_id=1,
                        action="BUY" if buy else "SELL",
                        symbol="NIFTY10MAR2622000CE",
                        qty=65,
                        avg_fill_price=105 if buy else 107,
                    )
                    result = fixture._post(endpoint, body)
                else:
                    return self.send_error(404)
                raw = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        with HTTPServer((LOCAL, 0), Handler) as server:
            host = f"http://{LOCAL}:{server.server_port}"
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                sdk = api(token, host=host, timeout=3)
                sdk.client.close()
                with httpx.Client(trust_env=False) as client:
                    sdk.client = client
                    return probe(sdk)
            finally:
                server.shutdown()
                thread.join()


def probe(sdk):
    checks = []

    def require(condition, name):
        if not condition:
            raise ValueError(name)
        checks.append(name)

    status = sdk.analyzerstatus()
    data = status.get("data", {})
    require(
        status.get("status") == "success"
        and data.get("analyze_mode") is True
        and data.get("mode") == "sandbox",
        "Analyzer in sandbox",
    )
    start = sdk.strategystart(strategy_id=1, mode="sandbox")
    legs = start.get("legs", [])
    require(
        start.get("status") == "success"
        and start.get("mode") == "sandbox"
        and start.get("run_id") == 1
        and len(legs) == 1
        and legs[0].get("ok") is True
        and legs[0].get("acknowledged") is True,
        "Entry acknowledged",
    )

    def read(sides):
        response = sdk.strategyorders(strategy_id=1, run_id=1)
        rows = response.get("data", [])
        require(
            response.get("status") == "success"
            and [o.get("action") for o in rows] == sides
            and len({o.get("broker_order_id") for o in rows}) == len(rows)
            and all(
                o.get("broker_order_id")
                and o.get("symbol") == "NIFTY10MAR2622000CE"
                and o.get("run_id") == 1
                and o.get("status") == "complete"
                and o.get("filled_qty") == o.get("qty") == 65
                for o in rows
            ),
            "Entry fill verified" if len(sides) == 1 else "Exit matched · flat",
        )
        return rows[0]["broker_order_id"]

    entry = read(["BUY"])
    require(entry == legs[0].get("broker_order_id"), "Order ID matched")
    stop = sdk.strategystop(strategy_id=1)
    require(
        stop.get("status") == "success"
        and stop.get("run_id") == 1
        and stop.get("stop_pending") is False
        and len(stop.get("exits", [])) == 1
        and stop["exits"][0].get("ok") is True,
        "Stop acknowledged",
    )
    require(entry == read(["BUY", "SELL"]), "Entry history preserved")
    return checks


class Market:
    def __init__(self, root=None):
        self.root = root
        self.strategy = None
        self.source = []
        self.control = Lock()
        self.execution = Lock()
        self.lock = Lock()
        self.client = None
        self.checks = []
        self.quotes = {}
        self.count = 0
        self.sessions = 0
        self.paused = Event()
        self.drop = Event()
        self.done = Event()

    def stream(self, ws):
        try:
            auth = json.loads(ws.recv(timeout=3))
            if auth != dict(action="authenticate", api_key=self.token):
                return
            ws.send(json.dumps(dict(type="auth", status="success", broker="mock")))
            req = json.loads(ws.recv(timeout=4))
            strategy = self.strategy
            universe = streamtrade.UNIVERSE if strategy else SYMBOLS
            if (
                req.get("action") != "subscribe"
                or req.get("mode") != (2 if strategy else 1)
                or sorted(req.get("symbols", []), key=lambda x: x["symbol"])
                != sorted(universe, key=lambda x: x["symbol"])
            ):
                return
            with self.lock:
                self.quotes.clear()
                self.sessions += 1
            while not self.done.wait(0.35):
                if self.drop.is_set():
                    self.drop.clear()
                    ws.close(1012, "simulated restart")
                    return
                if self.paused.is_set():
                    continue
                stamp = int(time.time() * 1000)
                if strategy:
                    if strategy.finished:
                        continue
                    for packet in streamtrade.packets(
                        self.source[strategy.cursor], stamp
                    ):
                        ws.send(json.dumps(packet))
                    continue
                for i, (symbol, base) in enumerate(PRICES.items()):
                    price = round(base * (1 + 0.002 * math.sin(stamp / 5100 + i)), 2)
                    ws.send(
                        json.dumps(
                            dict(
                                type="market_data",
                                exchange="NSE_INDEX",
                                symbol=symbol,
                                mode=1,
                                data=dict(timestamp=stamp, ltp=price),
                            )
                        )
                    )
        except (ConnectionClosed, TimeoutError, ValueError, TypeError):
            return

    def streamed(self, msg):
        with self.execution:
            self._process(msg)

    def _process(self, msg):
        if self.done.is_set() or self.paused.is_set() or self.drop.is_set():
            return
        self.tick(msg)
        try:
            self.strategy.accept(msg)
        except Exception:
            logging.exception("Paper stream held")
            self.strategy.finished = True
            self.strategy.report = self.strategy.report | dict(status="Held")

    def tick(self, msg):
        symbol = msg.get("symbol")
        data = msg.get("data", {})
        price, stamp = data.get("ltp"), data.get("timestamp")
        now = int(time.time() * 1000)
        if (
            symbol not in PRICES
            or msg.get("exchange") != "NSE_INDEX"
            or type(price) not in (int, float)
            or not math.isfinite(price)
            or price <= 0
            or type(stamp) is not int
            or not 0 <= now - stamp < 3000
        ):
            return
        with self.lock:
            old = self.quotes.get(symbol)
            if old and stamp <= old["timestamp"]:
                return
            self.count += 1
            self.quotes[symbol] = dict(
                symbol=symbol,
                price=price,
                timestamp=stamp,
                received=time.monotonic() - (now - stamp) / 1000,
                history=((old or {}).get("history", []) + [price])[-60:],
            )

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            rows = [
                dict(
                    symbol=x["symbol"],
                    price=x["price"],
                    history=x["history"],
                    timestamp=x["timestamp"],
                    age=round(now - x["received"], 2),
                )
                for x in self.quotes.values()
            ]
            client = self.client
            state = "Stopped"
            if client:
                state = (
                    "Reconnecting"
                    if not client.authenticated
                    else "Stale"
                    if len(rows) != len(PRICES) or any(x["age"] >= 3 for x in rows)
                    else "Streaming"
                )
            if client and self.strategy and self.strategy.finished:
                state = self.strategy.report["status"]
            return dict(
                strategy=self.strategy.report if self.strategy else None,
                mode="MOCK",
                state=state,
                checks=self.checks,
                quotes=rows,
                ticks=self.count,
                connections=self.sessions,
                paused=self.paused.is_set(),
            )

    def start(self, trade=False, options=None, key=None):
        if get_proxy_info(LOCAL, False)[0]:
            raise ValueError("Loopback proxy is not allowed")
        self.checks = []
        self.checks = validate_server()
        if key is not None:
            self.strategy = streamtrade.Stream.recover(self.root, key)
        else:
            self.strategy = streamtrade.Stream(self.root, options) if trade else None
        self.source = (
            dhan.download(streamtrade.DAY, streamtrade.DAY).to_dict("records")
            if trade
            else []
        )
        self.token = secrets.token_hex(16)
        self.done.clear()
        self.paused.clear()
        if key is not None:
            self.paused.set()
        self.drop.clear()
        with self.lock:
            self.quotes = {}
            self.sessions = self.count = 0
        self.server = serve(self.stream, LOCAL, 0, max_size=4096, close_timeout=1)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        try:
            self.client = api(
                self.token,
                host=f"http://{LOCAL}",
                ws_port=self.server.socket.getsockname()[1],
            )
            subscribe = (
                self.client.subscribe_quote if trade else self.client.subscribe_ltp
            )
            if not self.client.connect() or not subscribe(
                streamtrade.UNIVERSE if trade else SYMBOLS,
                on_data_received=self.streamed if trade else self.tick,
            ):
                raise ValueError("Mock feed subscription failed")
        except Exception:
            self.stop()
            raise

    def stop(self):
        self.done.set()
        if self.client:
            self.client.disconnect()
            self.client.client.close()
            self.client = None
        self.server.shutdown()
        self.thread.join()

    def command(self, body):
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            raise ValueError
        action = body["action"]
        if (
            action == "restore"
            and set(body) == {"action", "id"}
            and isinstance(body["id"], str)
            and not self.client
        ):
            self.start(True, key=body["id"])
        elif (
            action == "trade"
            and set(body) == {"action", "options"}
            and isinstance(body["options"], dict)
            and not self.client
        ):
            self.start(True, options=body["options"])
        elif set(body) != {"action"}:
            raise ValueError
        elif action in ("start", "trade") and not self.client:
            self.start(action == "trade")
        elif action == "suspend" and self.client and self.strategy:
            with self.execution:
                if not self.strategy.cursor or self.strategy.finished:
                    raise ValueError
                self.paused.set()
            self.stop()
            self.strategy.report = self.strategy.report | dict(status="Suspended")
        elif (
            action == "flatten"
            and self.client
            and self.strategy
            and not self.strategy.finished
        ):
            with self.execution:
                self.strategy.request_flatten()
            self.paused.clear()
        elif action == "stop" and self.client:
            if self.strategy and not self.strategy.finished:
                raise ValueError("Flatten the paper stream before disconnecting")
            self.stop()
        elif action == "pause" and self.client:
            self.paused.set()
        elif action == "resume" and self.client:
            self.paused.clear()
        elif action == "drop" and self.client:
            self.drop.set()
        else:
            raise ValueError
        return self.snapshot()
