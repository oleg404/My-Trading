"""The made-up Alpaca the desk's Alpaca tests trade against (test_alpaca_paper.py, test_alpaca_stops.py). It stands in
for alpaca_paper._send: fills every market order 0.1% worse than its price and keeps Alpaca's own rules (whole shares
for shorts, day orders for fractions, no order against a resting stop on the other side, shares kept by a resting
order). Importing it points the desk at a temp folder, before the desk's own modules load.
"""

import json
import os
import sys
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HOME = tempfile.mkdtemp(prefix="desk-alpaca-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import alpaca_paper  # noqa: E402

PRICES = {"NVDA": 150.0, "AAPL": 200.0, "BRK.B": 480.0, "HTB": 20.0, "PENNY": 0.5}
ASSETS = {s: {"fractionable": s != "BRK.B", "shortable": s != "HTB", "easy_to_borrow": s != "HTB"} for s in PRICES}
OPEN = ("new", "accepted")
no = lambda status, message: (status, {"code": status * 100000, "message": message})


class Broker:
    """Stands in for alpaca_paper._send. Keeps the paper account's positions and orders and every call it was sent."""

    def __init__(self):
        self.calls, self.orders, self.positions = [], {}, {}
        self.refuse = self.bad_key = self.down = self.closed = self.refuse_stop = False

    def __call__(self, method, url, headers, data):
        self.calls.append({"method": method, "url": url, "headers": headers, "data": data})
        if self.down:
            raise OSError("no route to host")
        if self.bad_key:
            return no(401, "request is not authorized")
        parts = urlsplit(url)
        path, query = parts.path, dict(parse_qsl(parts.query))
        last = path.rsplit("/", 1)[1]
        if path == "/v2/account":
            return 200, {"status": "ACTIVE", "equity": "100000", "cash": "99000", "buying_power": "198000", "shorting_enabled": True}
        if path.startswith("/v2/assets/"):
            return (200, {"symbol": last, "status": "active", "tradable": True} | ASSETS[last]) if last in ASSETS else no(404, f"asset not found for {last}")
        if path == "/v2/positions":
            return 200, [self._position(s) for s, q in self.positions.items() if q]
        if path.startswith("/v2/positions/"):
            return (200, self._position(last)) if self.positions.get(last) else no(404, "position does not exist")
        if path == "/v2/orders" and method == "GET":
            return 200, [o for o in self.orders.values() if o["status"] in OPEN and query.get("symbols") in (None, o["symbol"])]
        if path == "/v2/orders" and method == "POST":
            return self._order(json.loads(data))
        if path.startswith("/v2/orders/"):
            if method == "DELETE":
                self.orders[last]["status"] = "canceled"
                return 204, None
            return 200, self.orders[last]
        raise AssertionError(f"unexpected call: {method} {url}")

    def _position(self, symbol):
        qty = self.positions[symbol]
        return {"symbol": symbol, "qty": str(qty), "side": "long" if qty > 0 else "short", "avg_entry_price": str(PRICES[symbol]),
                "unrealized_pl": "1.5", "market_value": str(float(qty) * PRICES[symbol])}

    def _order(self, ask):
        symbol, qty, buy = ask["symbol"], Decimal(ask["qty"]), ask["side"] == "buy"
        have = self.positions.get(symbol, Decimal(0))
        resting = [o for o in self.orders.values() if o["symbol"] == symbol and o["status"] in OPEN]
        whole, closes = qty == qty.to_integral_value(), (have > 0 and not buy) or (have < 0 and buy)
        free = abs(have) - sum(Decimal(o["qty"]) for o in resting if o["side"] == ask["side"])  # not promised to an open order
        if self.refuse:
            return no(403, "insufficient buying power")
        if not whole and ask["time_in_force"] != "day":
            return no(422, "fractional orders must be DAY orders")
        if not whole and not ASSETS[symbol]["fractionable"]:
            return no(403, f"asset {symbol} is not fractionable")
        if any(o["side"] != ask["side"] for o in resting):
            return no(403, "potential wash trade detected. use complex orders")
        if closes and qty > free:
            return no(403, f"insufficient qty available for order (requested: {qty}, available: {free})")
        if ask["type"] == "stop":
            if self.refuse_stop:
                return no(422, "stop price must not be greater than base price")
            if not closes:
                return no(403, "no position to close")
            return 200, self._new(ask, "new")
        if not closes and not buy and not whole:
            return no(403, "fractional orders cannot be sold short")
        order = self._new(ask, "accepted" if self.closed else "new")
        if not self.closed:
            self._fill(order)
        return 200, order

    def _new(self, ask, status):
        order = {"id": uuid.uuid4().hex, "status": status, "filled_qty": "0", "filled_avg_price": None, "stop_price": None} | ask
        self.orders[order["id"]] = order
        return order

    def _fill(self, order):
        qty, buy = Decimal(order["qty"]), order["side"] == "buy"
        price = float(order["stop_price"] or PRICES[order["symbol"]]) * (1.001 if buy else 0.999)
        self.positions[order["symbol"]] = self.positions.get(order["symbol"], Decimal(0)) + (qty if buy else -qty)
        order.update(status="filled", filled_qty=order["qty"], filled_avg_price=str(price))

    # what happens at the broker without the desk asking
    def open_market(self):
        self.closed = False
        for order in [o for o in self.orders.values() if o["status"] == "accepted" and o["type"] == "market"]:
            self._fill(order)

    def stops(self, symbol=None):
        return [o for o in self.orders.values() if o["type"] == "stop" and o["status"] in OPEN and symbol in (None, o["symbol"])]

    def trigger(self, symbol):
        for order in self.stops(symbol):
            self._fill(order)

    def expire(self, symbol):
        for order in self.stops(symbol):
            order["status"] = "expired"

    def rest(self, symbol, price, tag=alpaca_paper.STOP_TAG, kind="stop"):
        """An order already resting against the position: a stop of the desk's, or with another tag somebody else's."""
        have = self.positions[symbol]
        return self._new({"symbol": symbol, "qty": str(abs(have)), "side": "sell" if have > 0 else "buy", "type": kind,
                          "time_in_force": "day", "stop_price": str(price), "client_order_id": f"{tag}{uuid.uuid4().hex[:8]}"}, "new")
