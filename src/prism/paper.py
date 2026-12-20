"""OpenAlgo SDK paper rehearsal. Only the local fixture implements transport."""

import json
from openalgo import api


class Fixture:
    # Bind only these SDK payload builders. No HTTP client or host exists.
    api_key = "offline-fixture"
    analyzerstatus = api.analyzerstatus
    strategystart = api.strategystart
    strategystop = api.strategystop
    strategyorders = api.strategyorders
    _strategy_request = api._strategy_request

    def __init__(self, path, fault):
        self.path = path
        self.fault = fault
        self.book = json.loads(path.read_text(encoding="utf8")) if path.exists() else []
        self.event = None

    def _make_request(self, endpoint, payload):
        if endpoint != "analyzer":
            raise ValueError
        safe = self.fault != "live"
        return dict(
            status="success",
            data=dict(analyze_mode=safe, mode="sandbox" if safe else "live"),
        )

    def _post(self, endpoint, payload):
        sid = payload["strategy_id"]
        orders = [o for o in self.book if o["run_id"] == sid]
        if endpoint == "strategy/orders":
            return dict(status="success", data=orders)
        event = self.event
        if not event or sid != event["run_id"]:
            raise ValueError
        entering = event["action"] == "BUY"
        if entering:
            if (
                endpoint != "strategy/start"
                or payload.get("mode") != "sandbox"
                or orders
            ):
                raise ValueError
        elif (
            endpoint != "strategy/stop"
            or len(orders) != 1
            or orders[0]["status"] != "complete"
        ):
            raise ValueError
        if self.fault == "missing":
            raise TimeoutError
        order = dict(
            event,
            broker_order_id=f"MOCK-{len(self.book) + 1}",
            status="complete",
            filled_qty=event["qty"],
        )
        if self.fault == "partial":
            order.update(status="open", filled_qty=event["qty"] // 2)
        if self.fault == "reject":
            order.update(status="rejected", filled_qty=0)
        self.book.append(order)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.book, allow_nan=False), encoding="utf8")
        tmp.replace(self.path)
        if self.fault == "timeout":
            raise TimeoutError
        leg = dict(
            leg_id=1,
            ok=self.fault != "reject",
            acknowledged=True,
            broker_order_id=order["broker_order_id"],
        )
        if entering:
            return dict(status="success", mode="sandbox", run_id=sid, legs=[leg])
        return dict(
            status="success",
            run_id=sid,
            stop_pending=self.fault == "partial",
            exits=[leg],
        )


def planned(orders):
    """One preconfigured mock batch strategy for each visible round trip."""
    events = []
    held = {}
    for ticket in orders:
        if not ticket["filled"]:
            continue
        owner = ticket["strategy"]
        symbol = ticket["symbol"]
        qty = ticket["filled"]
        if ticket["side"] == "BUY":
            if owner in held:
                raise ValueError
            sid = len(events) + 1
            held[owner] = (sid, symbol, qty)
        else:
            if owner not in held:
                raise ValueError
            sid, contract, size = held.pop(owner)
            if (symbol, qty) != (contract, size) or ticket["side"] != "SELL":
                raise ValueError
        events.append(
            dict(
                run_id=sid,
                symbol=symbol,
                action=ticket["side"],
                qty=qty,
                avg_fill_price=ticket["price"],
                placed_at=ticket["at"],
                owner=owner,
            )
        )
    return events


def sandbox(client):
    try:
        reply = client.analyzerstatus()
    except (TimeoutError, ConnectionError):
        return False
    if not isinstance(reply, dict) or reply.get("status") != "success":
        return False
    data = reply.get("data")
    return (
        isinstance(data, dict)
        and data.get("analyze_mode") is True
        and data.get("mode") == "sandbox"
    )


def sync(desk, state, fault=None):
    if fault is None:
        fault = state["paper"].get("armed", "none")
    if fault not in ("none", "timeout", "missing", "live", "partial", "reject"):
        raise ValueError
    root = desk.root / "paper"
    root.mkdir(exist_ok=True)
    paper = state.setdefault(
        "paper", dict(mode="MOCK", confirmed=[], pending=None, recovered=0)
    )

    def finish(status):
        paper["status"] = status
        return desk.commit(state)

    try:
        client = Fixture(root / (state["id"] + ".json"), fault)
    except (OSError, ValueError):
        return finish("History mismatch")
    if not isinstance(client.book, list) or any(
        not isinstance(row, dict)
        or type(row.get("run_id")) is not int
        or not isinstance(row.get("broker_order_id"), str)
        or row.get("action") not in ("BUY", "SELL")
        for row in client.book
    ):
        return finish("History mismatch")
    paper["armed"] = "none"
    if not sandbox(client):
        return finish("Blocked mode")
    events = planned(desk.visible(state)["orders"])
    confirmed = paper["confirmed"]
    if len(confirmed) > len(events) or any(
        not matches(row, event) for row, event in zip(confirmed, events)
    ):
        return finish("History mismatch")
    # Each run belongs to exactly one mock strategy in this isolated session.
    book = []
    for sid in sorted({x["run_id"] for x in events}):
        reply = client.strategyorders(strategy_id=sid, run_id=sid)
        if reply.get("status") != "success":
            return finish("Unknown")
        book.extend(reply["data"])
    if (
        len({row.get("broker_order_id") for row in book}) != len(book)
        or len(book) != len(client.book)
        or len(book) < len(confirmed)
        or len(book) > len(confirmed) + bool(paper["pending"])
    ):
        return finish("History mismatch")
    for row in confirmed:
        if book.count(row) != 1:
            return finish("History mismatch")
    if len(confirmed) == len(events) and not paper["pending"]:
        paper["armed"] = fault
    for event in events[len(confirmed) :]:
        sid = event["run_id"]
        recovering = paper["pending"] is not None
        if recovering:
            client.fault = "none"
            if event != paper["pending"]:
                return finish("History mismatch")
        else:
            if not sandbox(client):
                return finish("Blocked mode")
            paper["pending"] = event
            finish("Unknown")  # persist before the mock request
            client.event = event
            try:
                if event["action"] == "BUY":
                    reply = client.strategystart(strategy_id=sid, mode="sandbox")
                else:
                    reply = client.strategystop(strategy_id=sid)
            except TimeoutError:
                return finish("Unknown")
            if (
                reply.get("status") != "success"
                or reply.get("run_id") != sid
                or (event["action"] == "BUY" and reply.get("mode") != "sandbox")
                or (
                    event["action"] == "SELL"
                    and reply.get("mode", "sandbox") != "sandbox"
                )
            ):
                return finish("Unknown")
        snapshot = client.strategyorders(strategy_id=sid, run_id=sid)
        rows = [r for r in snapshot["data"] if r["action"] == event["action"]]
        if snapshot["status"] != "success" or len(rows) != 1:
            return finish("Unknown")
        order = rows[0]
        if not matches(order, event):
            return finish(
                "Rejected" if order["status"] == "rejected" else "Unconfirmed"
            )
        confirmed.append(order)
        paper["pending"] = None
        paper["recovered"] += int(recovering)
        client.fault = "none"
    return finish("Synced" if not paper["pending"] else "Unknown")


def matches(order, event):
    return (
        all(order.get(k) == v for k, v in event.items())
        and order.get("status") == "complete"
        and order.get("filled_qty") == event["qty"]
        and bool(order.get("broker_order_id"))
    )
